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

With `TRAJECTORY_CAPTURE_ENABLED=true`, remote sandboxes get
`OPENHANDS_TRAJECTORY_SPOOL` and `OPENHANDS_TRAJECTORY_CLOUD_URL`, and the agent
server uploads sealed journal batches to `trajectory_router.py`:

- `GET /api/v1/webhooks/trajectories/{conversation_id}/{capture_id}/journal`
  returns the stored watermark so the sender can resume.
- `POST .../journal?first=N` commits a batch; `PUT .../journal/fragments/{sha256}`
  stages a fragment of a large one.

Requests authenticate with the sandbox session key and must name a conversation
of that sandbox. Objects go to the configured GCS or S3 event store with
conditional writes under
`users/<owner>/trajectories/<conversation_hex>/<capture_hex>/journal/`. The
first write claims `users/<owner>/trajectories/<conversation_hex>/lineage/capture.json`;
another capture of the same conversation gets HTTP 409. When capture is off or
the event store is neither GCS nor S3, the receiver answers 404 with
`X-OpenHands-Trajectory-Error: capture-disabled` so the sender stops.
