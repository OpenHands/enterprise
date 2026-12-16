# Event Callbacks

Manages webhooks and event callbacks for external system integration.

## Overview

This module provides webhook and callback functionality, allowing external systems to receive notifications when specific events occur within OpenHands conversations.

## Key Components

- **EventCallbackService**: Abstract service for callback CRUD operations
- **SqlEventCallbackService**: SQL-based callback storage implementation
- **EventWebhookRouter**: FastAPI router for webhook endpoints

## Features

- Webhook registration and management
- Event filtering by type and conversation
- Callback result tracking and status monitoring
- Retry logic for failed webhook deliveries
- Secure webhook authentication

## Trajectory journals

With `TRAJECTORY_CAPTURE_ENABLED` set to `true` or `1`, remote sandboxes get
`OPENHANDS_TRAJECTORY_CLOUD_URL` (`<web_url>/api/v1/webhooks`) and
`OPENHANDS_TRAJECTORY_SPOOL` (`/var/openhands/trajectories`, the runtime volume's
state directory), and the agent server uploads its journal rows to
`trajectory_router.py`:

- `GET /api/v1/webhooks/trajectories/{conversation_id}/{capture_id}` returns
  `{"acked_through": M}`, 0 when nothing is stored.
- `POST .../{conversation_id}/{capture_id}?first=N` stores an
  `application/x-ndjson` body holding rows N..L. It answers 200 with the new
  watermark, or 409 with the current one when N is not M+1.

Requests authenticate like the other webhook routes: with `X-Callback-Key` when
the sandbox has a callback key (a wrong key is never rescued by a valid session
key), or with `X-Session-API-Key` for a sandbox without one. They must name a
conversation of that sandbox. The receiver treats rows as opaque lines and writes to the
event-store bucket (GCS or S3), under
`users/<owner>/trajectories/<conversation_hex>/<capture_hex>/`: a create-only
`segments/<first>-<last>.ndjson` per batch, then `head.json` by
compare-and-swap. A retry with the same bytes succeeds; different bytes for a
stored range answer 422. It answers 410 when capture is off, the event store is
neither GCS nor S3, the store rejects conditional writes, or the conversation
has no owner, and 503 with `Retry-After` when storage fails or the conversation
is not registered yet.

Warm runtime configs must carry the same two variables, or warm runtimes stop
matching start requests.

Pausing or deleting a running sandbox revokes its session key, so the app first
calls the agent server's `POST /api/conversations/unload`: it closes every loaded
conversation and uploads the rest of each journal, `capture_end` included, while
the key is still valid. Agent servers without the endpoint answer 404 or 405; for
them, a deleted sandbox (or one paused and never resumed) loses the rows since its
last upload.
