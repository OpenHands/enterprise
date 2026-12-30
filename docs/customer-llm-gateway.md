# Customer LLM gateway: admin API

An organization can send its members' LLM requests through its own
OpenAI-compatible gateway, for example LiteLLM or Bifrost. Each member gets
their own gateway key. OpenHands keeps the keys encrypted and adds the right one
to each request in its relay, so a key never enters a sandbox.

An org owner or admin sets this up over HTTP, with no shell access to the
deployment:

1. Save the gateway configuration. OpenHands checks the gateway before saving.
2. Set each member's key. OpenHands checks each key against the gateway before
   saving it.

A wrong key or an unreachable gateway is refused when you save it, with the
reason. It does not surface later as a member's failed conversation.

## Before you start

The deployment must set `CUSTOMER_GATEWAY_ENABLED=true` (`1` also works). Use
`docker-compose.customer-gateway.yml` with Docker Compose. While the setting is
off, every route below answers `404`.

### Who may call the API

You must be an **owner** or **admin** of the organization, and call the API in
one of two ways:

- From your browser session, signed in to OpenHands.
- With an API key that has the `org_admin` access level. Create it while signed
  in:

  ```bash
  curl -X POST "$OPENHANDS_URL/api/keys" \
    -H 'Content-Type: application/json' \
    --cookie "$SESSION_COOKIE" \
    -d '{"name": "llm-gateway-admin", "org_id": "'"$ORG_ID"'", "token_role": "org_admin"}'
  ```

These credentials are always refused, even when they belong to an admin:

- A full-access API key, because a sandbox can hold its owner's key.
- A key with any other access level.
- Any sandbox credential, such as the `OPENHANDS_API_KEY` inside a sandbox.

So an agent can never change the gateway or read members' keys.

Every write is recorded in the organization's audit log, with the admin who
made it. Member keys are never in the log or in any response.

The examples below use these shell variables:

```bash
export OPENHANDS_URL=https://openhands.example.com
export ORG_ID=<organization id>
export KEY=<org_admin API key>
export API="$OPENHANDS_URL/api/organizations/$ORG_ID/llm-gateway"
```

## Connect the gateway

### Configuration

| Field | Required | Meaning |
| --- | --- | --- |
| `base_url` | yes | The gateway's OpenAI-compatible base URL, for example `https://gateway.example.com/v1`. It must be `https`, and must not resolve to an internal address. |
| `models` | yes | The model catalog: the name members choose (the alias) mapped to the gateway's model name. |
| `default_alias` | no | The alias used when a member launches without choosing a model. It must be a key of `models`. |
| `credential_header` | no | The header that carries the member's key. The default is `authorization`, sent as `Bearer <key>`. Use another name, such as `x-api-key`, to send the bare key. |
| `protocol` | no | Only `openai_chat_completions`. |
| `capabilities` | no | Any of `stream` and `tools`. Both by default. |

The configuration holds no secret. Fields that are not in the table are refused.

### Check a configuration without saving it

```bash
curl -X POST "$API/probe" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"config": {"base_url": "https://gateway.example.com/v1",
                  "models": {"claude-sonnet": "anthropic/claude-sonnet-4-5"}}}'
```

The answer is `{"ok": true, ...}`, or `{"ok": false, "detail": "<reason>"}`.

### Save it

```bash
curl -X PUT "$API" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"enabled": true,
       "config": {"base_url": "https://gateway.example.com/v1",
                  "models": {"claude-sonnet": "anthropic/claude-sonnet-4-5",
                             "gpt": "openai/gpt-5"},
                  "default_alias": "claude-sonnet"}}'
```

- `PUT` replaces the whole configuration.
- With `"enabled": true`, the gateway is probed first. If the probe fails, the
  answer is `422` with the reason, and nothing is saved.
- With `"enabled": false`, there is no probe, so you can switch off a gateway
  that is down. Turning it back on probes it again.
- Turning the gateway on refuses sandboxes that were started before then.
  Editing an enabled gateway does not.
- Changing the scheme, host or port of `base_url` removes every member's key,
  because the relay would otherwise send those keys to the new host. Such a
  save answers `409` unless you add `"remove_member_keys": true`. After it, set
  the keys again. A change to the path only keeps the keys.

`GET "$API"` returns the saved configuration, `enabled`, `enabled_since`, and
who changed it last. If the saved configuration no longer validates, for
example after a deployment setting changed, `config` is `null` and
`config_error` says why.

## Members' keys

A key may only be set for an active, human member of the organization. Service
accounts and invited, disabled or removed members are refused before the key
is sent to the gateway. `models` lists the aliases from the catalog the member
may use.

### Set or rotate one key

```bash
curl -X PUT "$API/credentials/$USER_ID" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"key": "sk-member-key", "models": ["claude-sonnet", "gpt"]}'
```

The key is checked against the gateway's `GET /models` first. If the gateway
refuses it, the answer is `422` and nothing changes. A saved key replaces the
member's previous key and raises its `credential_version`.

If the gateway's `/models` needs no key, any key passes the check. The key is
then saved with `last_validated_at` left empty.

### Set many keys at once

```bash
curl -X POST "$API/credentials/import" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"rows": [
        {"email": "ana@example.com", "key": "sk-ana", "models": ["claude-sonnet"]},
        {"user_id": "8d0f…", "key": "sk-ben", "models": ["claude-sonnet", "gpt"]}
      ]}'
```

- Each row names a member by `email` or by `user_id`, never both. Emails match
  regardless of case. If two members share an email, name that member by
  `user_id`.
- An import takes 1 to 500 rows.
- Each row is checked and saved on its own, so one bad row does not stop the
  others. The answer is `200` with one result per row, in order:

  ```json
  {
    "saved": 1,
    "failed": 1,
    "results": [
      {"row": 0, "user_id": "…", "email": "ana@example.com", "saved": true,
       "detail": null, "status": {"fingerprint": "…", "credential_version": 1, "...": "..."}},
      {"row": 1, "user_id": "8d0f…", "email": null, "saved": false,
       "detail": "the gateway check failed: the gateway refused the key (HTTP 401)",
       "status": null}
    ]
  }
  ```

- A member named in more than one row is refused in all of those rows.
- Send a failed row again once it is fixed. Rows that were saved can be sent
  again: they rotate the key.

### See who is onboarded

```bash
curl "$API/credentials" -H "Authorization: Bearer $KEY"
```

This returns one entry per member who has a key: `user_id`, `email`, the key's
`fingerprint` (the first 12 hex digits of its SHA-256), `credential_version`,
`enabled`, `allowed_models` and `last_validated_at`. The key itself is never
returned.

### Disable, enable or remove a key

```bash
# Cut a member off. Their running sandboxes are refused on their next request.
curl -X PATCH "$API/credentials/$USER_ID" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"enabled": false}'

# Let them back in. New conversations work. Sandboxes started before the
# disable stay refused until they get a new token.
curl -X PATCH "$API/credentials/$USER_ID" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"enabled": true}'

# Remove the key. The member needs a new key to use the gateway again.
curl -X DELETE "$API/credentials/$USER_ID" -H "Authorization: Bearer $KEY"
```

These calls do not contact the gateway. They answer `404` when the member has
no key.

## Status codes

| Code | Meaning |
| --- | --- |
| `200` / `204` | Saved, or removed. |
| `401` | No credential. |
| `403` | Not an owner or admin of the org, or a credential that may not administer the gateway (see above). |
| `404` | The feature is off, the org has no gateway (`GET`), or the member has no key (`PATCH`, `DELETE`). |
| `409` | The save moves the gateway to another host. Send it again with `remove_member_keys`. |
| `422` | Refused, with the reason in `detail`: invalid configuration, failed gateway check, unknown alias, or a member who may not hold a key. Submitted keys are never echoed. |

## Alternative: the operator CLI

Operators with shell access to the app container can still use the CLI. It calls
the same service as the API, but it does **not** check the gateway before it
saves. Keys are read from stdin, never from the command line.

```bash
docker compose exec app python -m server.customer_gateway.cli set-org --org "$ORG_ID" --profile-file gateway.json
docker compose exec -T app python -m server.customer_gateway.cli set-key --org "$ORG_ID" --user "$USER_ID" --models claude-sonnet,gpt < key.txt
docker compose exec app python -m server.customer_gateway.cli disable|enable|remove --org "$ORG_ID" --user "$USER_ID"
docker compose exec app python -m server.customer_gateway.cli status --org "$ORG_ID"
```

`--profile-file` holds the configuration JSON described above. Use
`--disable` to save the gateway off, and `--remove-member-keys` to move it to
another host. Writes from the CLI are recorded as `operator-cli:<name>`, where
the name is `CUSTOMER_GATEWAY_OPERATOR`, or the shell user if that is not set.
