# JWT data rotation

Keep this PR artifact from the reviewed commit before merging. The PR artifact cleanup can remove it from the branch.

## Before running a scan

Confirm the candidate inventory with the app team and the target database schema. It lists fields found through ORM encryption types and calls that encrypt or decrypt values directly. Check every listed table and column. Resolve any differences between the schema and the inventory before running the tool.

Check fields that store ciphertext inside JSON. For example, `auth_providers.details` has an encrypted client secret, and `offline_tokens.offline_token` stores an encrypted value under `tokens` in a JSON string.

The candidate has no plaintext allowlist. If the target database contains known plaintext, approve narrow patterns for those fields. Use the same approved inventory for the baseline scan, backfill, and retirement scan. A missing table or column fails the scan.

Before rotating any keys, take a managed backup of the target database and verify that an isolated restore can read it with the retained keys.

## Run with the compatible Enterprise image

Use an isolated runner with the compatible Enterprise image. On Kubernetes, run a dedicated Job in the target application's namespace. Give the runner the same database configuration and key references as the target application. Mount the reviewed Python file and approved inventory separately. The Enterprise image does not package these files.

Use `/app` for the working directory and Python module search path. Confirm the target, the expected database name, and the full expected primary key ID before starting a run.

- Before promotion, use `--mode scan --expect-primary <OLD_KEY_ID>`. Verify that the report covers the approved inventory and shows zero unreadable values. Each read batch uses a read-only transaction.
- If you must repair data protected by a recovery key before promotion, use `--mode backfill --source-key-id <RECOVERY_KEY_ID> --expect-primary <OLD_KEY_ID>`. Scan again and check that zero values still use the recovery key.
- After every writer uses the new primary, run `--mode scan --expect-primary <NEW_KEY_ID>` to establish a baseline. Then run `--mode backfill --expect-primary <NEW_KEY_ID>`. Each batch locks its rows, preserves the stored format, and skips values already protected by the primary. On failure, the tool rolls back the current batch. Earlier batches stay committed. Fix the failure before rerunning.
- Before retirement, use `--mode verify --expect-primary <NEW_KEY_ID>`. The verifier tries the primary key alone and fails if any value is unreadable. Check the target's token lifetimes and expiry of temporary encrypted data before removing older keys.
- Pass `--expect-database <DATABASE_NAME>` and `--inventory /mounted/inventory.json` in every mode. The report lists field names and counts. The tool exits nonzero on unreadable values or an invalid configuration.

## Local checks

Run the PostgreSQL fixture tests from the repository root with `python -m pytest -p tests.unit.conftest .pr/jwt-key-rotation/test_jwt_data_rotation.py`.
