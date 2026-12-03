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

## First trajectory enrollment

Before enabling trajectory receipts or draining the pending-message queue for a pilot cohort, pause submissions and queue processing for the cutover. Use the Enterprise app-server database configuration with read-only PostgreSQL access and the matching trajectory-enabled SDK build. Run one snapshot for the full, explicitly enrolled set of conversation IDs.

```bash
python -m openhands.app_server.pending_messages.snapshot_trajectory_queue \
  --conversation-id "$PILOT_CONVERSATION_ID" \
  --output legacy-queue-receipts.json
```

Repeat `--conversation-id` for additional pilot conversations. The command creates a new file from a read-only, repeatable-read SQL transaction. It follows both conversation IDs and stored start-task aliases, including tasks predating the receipt writer. Queue rows supply their original request IDs and the same content digests as replay. Only requested receipts are emitted. Keep the original snapshot, SHA-256, cutoff time, and exact conversation ID list with the independent admission inventory. An unresolved task alias or conflicting conversation identity blocks the snapshot. Resolve that lineage before using a successful snapshot for cutover.

After the snapshot succeeds, enable receipt handling before resuming submissions or processing. Include the snapshot in every comparison and selection for the cohort, together with the complete Cloud receipt inventory and independent run admissions. The SDK verifier accepts the joined array through `--ingress-receipts`.

```bash
jq -s add legacy-queue-receipts.json cloud-ingress-receipts.json > ingress-receipts.json
python -m openhands.agent_server.persistence.trajectory compare \
  "$ARCHIVE_STORE" "$SEAL" "$ADMISSION" --ingress-receipts ingress-receipts.json
```

Use this procedure for a fixed cohort with conversation IDs assigned before enrollment. An existing task with no requested or started conversation ID cannot be associated with that cohort from SQL. A queue key with neither a conversation UUID nor a task UUID cannot name a cohort member. Exclude these from the cohort inventory. If external evidence identifies either as a member, resolve the mapping or hold that member before enrollment.

The snapshot provides an independent denominator for rows still present in SQL. A pending row remains a delivery hold until its later receipts and verified journal account for it. Earlier purged rows and SQL aliases with missing lineage require separate evidence. A regenerated snapshot after queue processing cannot establish their disposition. If the first snapshot or another authoritative inventory is unavailable, keep the affected cohort out of delivery and legacy retirement. This command is an operator procedure. The deployment and comparator do not invoke it automatically.
