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

## Scan, canary, and backfill

Pass `--expect-database <DATABASE_NAME>` and `--inventory /mounted/inventory.json` in every mode.

1. **Read-only baseline.** Before promotion, use `--mode scan --expect-primary <OLD_KEY_ID>` for the full inventory. Verify that the report covers every approved field and shows zero unreadable values. After promotion, confirm every writer uses the new primary. Run the full scan again with `--expect-primary <NEW_KEY_ID>` and save the counts by key.
2. **Read-only canary.** Write a private JSON scope file that maps each selected table to a list of row keys. Use the exact primary key column names. Use JSON numbers for integer keys and strings for text or UUID keys. For example, `{"offline_tokens":[{"user_id":"rotation-test-user"}]}` selects one test row. Run `--mode scan --scope-file /mounted/canary.json` and confirm the selected rows still contain values protected by the source key.
3. **Canary write.** Use `--mode backfill --scope-file /mounted/canary.json` with the same expected primary. Scope validation fails before writing if a selected key is missing or invalid. Re-run the scoped scan and require zero values under the source key. Confirm a saved credential works in the application before expanding.
4. **Full write.** Use `--mode backfill --all-rows` only after the canary passes. Start one runner. If you pre-repair data under a recovery key, follow the same scoped sequence with the old primary and pass `--source-key-id <RECOVERY_KEY_ID>` to each write. Check that no values still use the recovery key before removing it.
5. **Read-only retirement check.** Re-run the full scan and require zero old-key or recovery-key values and zero unreadable values. Use `--mode verify --expect-primary <NEW_KEY_ID>` without a scope file to authenticate the complete inventory with the new key alone. Confirm the target's token lifetimes and expiry of temporary encrypted data before retiring older keys.

A write requires either `--scope-file` or `--all-rows`. Keep actual scope files out of Git and operator logs.

## Watch and stop a run

Use one Kubernetes Job with `parallelism: 1`, `completions: 1`, and `backoffLimit: 0`. Use the target context and namespace on every command.

- Watch with `kubectl --context <CONTEXT> -n <NAMESPACE> logs -f job/<JOB>`.
- Stop with `kubectl --context <CONTEXT> -n <NAMESPACE> delete job <JOB>`. Save the logs first if the Job has already stopped.

The tool logs a run ID and row and rewrite counts after each committed batch. Save the logs under that run ID before retrying. The final report gives field counts by key and format. It lists absent values, known plaintext, and unreadable values separately. The report contains no row IDs or stored values.

PostgreSQL waits up to 2 seconds for a lock and 30 seconds per statement by default. Set `--lock-timeout-ms` and `--statement-timeout-ms` to match the target's agreed limits. Stop on the first timeout, unreadable value, or failed write batch. The current batch rolls back and earlier batches stay committed. Fix the error before retrying. A retry skips values already protected by the primary.

## Local checks

Run the PostgreSQL fixture tests from the repository root with `python -m pytest -p tests.unit.conftest .pr/jwt-key-rotation/test_jwt_data_rotation.py`.
