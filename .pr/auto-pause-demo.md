# Auto-pause agents demo: tracker

Goal: show that fast, full-memory pause/resume lets many agents share too little hardware.
An orchestrator starts subagents and pauses while it waits. Each subagent pauses after it
reports back. The cluster has fewer slots than agents, so agents pause and resume to make
room and pick up where they left off. Demo only; not production code.

Branch `jl/agent-auto-pause-demo` (draft PR #1942), stacked on `jl/opensandbox-sandbox-provider`
(draft PR #1559). Demo runs on OpenSandbox 1.3.1 on a GKE test cluster.

## Decisions

- Opt-in at conversation start: `pause_when_idle: true` on `POST /api/v1/app-conversations`.
  Off by default. Stored as the reserved tag `pausewhenidle`, so no migration. Subagents inherit it.
- An agent pauses itself by ending its turn. The app pauses the sandbox as soon as the webhook
  reports `finished`, `waiting_for_confirmation` or `error`. No sweep.
- The agent server batches webhook events (flush after 30 s by default). OpenSandbox sandboxes
  get `flush_delay` 1 s so the app learns about the idle state quickly.
- Messages to a paused agent go into the existing `pending_messages` table. The app resumes the
  sandbox and delivers them in order, deleting each one only after the agent server accepts it.
- A per-conversation Postgres advisory lock keeps a pause and a delivery from overlapping.
- Subagents get their own sandboxes through app MCP tools (no SDK release needed).
- When a subagent's turn ends, the app queues its last message to the parent, which wakes the parent.
- When no slot is free, creates and resumes wait for one.
- Template: `ghcr.io/openhands/agent-server:1.63.1-python-minimal`, 1 CPU, 2 GiB.
- Deploy as a thin image on top of the provider branch's enterprise-server image, with the changed
  files copied in.

## Tasks

- [x] 0. Branch and tracker
- [x] 1. Opt-in flag `pause_when_idle` → tag `pausewhenidle`
- [x] 2. Message queue and wake: `POST /api/v1/app-conversations/{id}/queue-message`
- [x] 3. Pause on idle from the webhook
- [x] 4. Webhook `flush_delay` 1 s for OpenSandbox sandboxes
- [x] 5. MCP tools: `start_subagent`, `send_message`, `list_subagents`
- [x] 6. Subagent report-back to the parent (in `auto_pause.on_turn_ended`)
- [x] 7. Wait for capacity on create and resume
- [x] 8. Minimal template, 1 CPU / 2 GiB (built in 49 s), pool slot 1 CPU / 3Gi
- [x] 9. Demo image on app + worker
- [x] 10. Demo env: pool capped at 3 sandboxes (`maxSandboxesPerPod: 3`, one Fastlet), LLM timeout 45 s
- [x] 11. Run the demo and record results

## Notes for the deploy

- Subagents are linked with the reserved tag `subagentof`, not `parent_conversation_id`, because
  a `parent_conversation_id` child shares the parent's sandbox and is hidden from the list.
- Env to set on the app: `OPENSANDBOX_MAX_NUM_SANDBOXES` (high, e.g. 100, or start/resume pause
  the user's oldest sandbox) and `OPENSANDBOX_RESUME_TIMEOUT_SECONDS` (e.g. 1800; also the wait
  for a free slot on create). MCP tools call the REST API at `OH_INTERNAL_API_URL`
  (default http://127.0.0.1:3000).

## Log

- 2026-12-16: plan approved; items 4–6 of the plan are in scope; demo must run on OpenSandbox.
- 2026-12-16: tasks 1–7 implemented with unit tests for the touched modules; not yet run end to end.
- 2026-12-16: smoke test passed: paused 2.5 s after the turn ended; a queued message had the sandbox running in 1.3 s and the agent working in 2.9 s; file state kept; paused again 2.5 s after the second turn. LLM: openrouter/anthropic/claude-haiku-5.5.
- 2026-12-16: orchestrator + 3 subagents (poems) worked: all reports arrived, final answer correct, each
  subagent paused 2–3 s after reporting. The orchestrator stayed running because the reports arrived
  while it was still working; the demo needs longer subagent tasks. `start_subagent` calls ran one
  after another, ~5 s each. The orchestrator assumed subagents share its files; the tool text should say
  their files stay in their own sandbox.
- 2026-12-16: full-memory test: a background process kept PID 841 and token
  26fd2848 across a 31 s pause. An outside probe read counter 5 just before the pause and 6 just after,
  35 s apart. Paused 1.6 s after the turn ended; sandbox running 1.7 s and agent working 2.8 s after
  the message was queued.
- 2026-12-16: 7 agents on 3 slots, take 1: correct final table, but one subagent hung 300 s after a
  resume. Its LLM request went out on a pooled HTTPS connection from before the pause, and nothing
  came back until the SDK's 300 s timeout. (The guest clock does not advance while paused, so the pool
  thinks the connection is fresh.) Also: OpenSandbox 1.3.1 reports `Resuming`, which the provider
  mapped to ERROR; and one report was delivered twice after a 30 s read timeout on the message post.
- 2026-12-16: fixed (`Resuming`/`Creating` map to STARTING; message post timeout 300 s) and
  deployed. Test user LLM timeout set to 45 s to bound a stale
  connection hang. The stale-connection problem itself is not fixed.
- 2026-12-16: 7 agents on 3 slots, take 2 (the one in the video): 216 s, never more than 3 running,
  17 pauses, 10 resumes, 12 reports with no duplicates, correct final table. Pause a median 2.7 s
  after a turn ended. Resumes with a free slot: agent server ready in 1.8-2.3 s (median 2.2), agent
  working median 3.2 s. Four resumes waited for a slot (7-43 s) when the orchestrator messaged all six
  subagents at once; OpenSandbox takes the resume with 202 and queues it until a slot frees.
- 2026-12-24: stack rebased onto main (SDK 1.73.1) and the provider ported to the current sandbox
  service interface. Unit tests pass; not re-run on the cluster. The deployed demo image is still
  the pre-rebase build.
