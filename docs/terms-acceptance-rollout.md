# Rolling out updated Terms and Privacy Policy

1. Migrate the database to revision 240. No historical acceptance events are inferred or backfilled.
2. Coordinate publication of counsel's final documents with the website team. Archive both exact documents (including the applicable self-hosted Terms) against the rollout timestamp. Use a new timestamp whenever either document changes.
3. Deploy the matching frontend and backend before the cutoff. Set `TOS_EFFECTIVE_AT` identically on all backend instances to the agreed ISO 8601 UTC timestamp, e.g. `2027-01-15T12:00:00Z`. Leave it unset until a cutoff is agreed. At the cutoff, older browser sessions must sign in again; human API keys require current acceptance. Service accounts do not accept legal documents.
4. Verify with a test account that Continue requires the single checkbox accepting the Terms and acknowledging the Privacy Policy and that `terms_acceptance` records the account ID, UTC time and document-pair version. The `pre-rollout` version denotes the documents published before the configured cutoff. Keep the rollout timestamp set after launch.
5. Have support ready to verify and fulfill account-export requests. The acceptance endpoint does not award credits; the website campaign and credit fulfillment are separate.
