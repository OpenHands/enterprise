# PLTF-4156 dev JWT data rotation

This directory is a PR artifact. Keep this directory from the reviewed commit before merging. The PR artifact cleanup can remove it from the branch.

## Before running a scan

The candidate inventory contains fields found through ORM encryption types and manual encrypt and decrypt callers. Confirm it with the app team and the live dev schema. Check that every listed table and column exists. Resolve model and schema differences explicitly. Confirm the encrypted JSON path in `auth_providers.details` and the nested JWE in `offline_tokens.offline_token`. The latter is a JSON string that stores the token under `tokens`. Dev schema revision 237 also has `service_account_git_connections.credentials`, an encrypted JSON column with a composite primary key.

The candidate has no plaintext allowlist. If dev has known plaintext, approve narrow patterns on the affected fields before using the inventory for Gate P. Use the same approved copy for the baseline, backfill, and retirement scan. A missing table or column fails the scan. A field can report absent, known plaintext, unreadable, or an authenticated ciphertext count by format and key ID.

Phase 1 requires a managed backup of the dev database and proof that it restores with the retained keys. The Cloud SQL backup request returned HTTP 403 for the configured operator. The current app still uses the existing primary. No Secret change, backfill, or promotion has run.

## Use the compatible Enterprise image

Run a dedicated Job in dev namespace `openhands` with the released compatible Enterprise image. Use the same database and JWT Secret references as the app. Mount the reviewed Python file and approved inventory from a ConfigMap. The files contain no secret values. Set the Job's working directory to `/app` and its module search path to `/app`. The application image does not package these PR artifacts.

Use the full expected key ID and expected database name for each run. Verify the cluster context separately before submitting the Job.

- Gate P uses `--mode scan --expect-primary <OLD_KEY_ID> --expect-database openhands`. Pass only with all approved fields reported and zero unexplained unreadable values. Each read batch uses a read-only transaction.
- To repair #2934 rows first, use `--mode backfill --source-key-id <RECOVERY_KEY_ID> --expect-primary <OLD_KEY_ID>`. Run the baseline scan again and confirm there are zero values under the recovery key.
- After Gate B, run `--mode scan --expect-primary <NEW_KEY_ID> --expect-database openhands` for the backfill dry run. The write pass uses `--mode backfill --expect-primary <NEW_KEY_ID>`. Each write batch takes row locks, preserves the wire format, and skips values already under the primary. A failure rolls back that batch. Earlier batches remain committed, so fix the failure and rerun.
- Before retirement, run `--mode verify --expect-primary <NEW_KEY_ID> --expect-database openhands`. The verifier uses the primary alone and fails if any value is unreadable.
- Every mode requires `--inventory /mounted/inventory.json`. Every mode emits counts and field names only. It exits nonzero on unreadable values or an invalid configuration.

The live rollout still requires review of the app and chart PRs, the published compatible image and rendered chart, the observed key-loading gates, and the token and Redis expiry gates in revision 6.

## Local checks

Run the PostgreSQL fixture tests from the repository root with `python -m pytest -p tests.unit.conftest .pr/jwt-key-rotation/test_jwt_data_rotation.py`.
