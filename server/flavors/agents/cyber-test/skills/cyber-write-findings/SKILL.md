---
name: cyber-write-findings
description: How to write a finding of a security test so the owner of the site understands it and can act on it - title, severity, confidence, evidence with secrets hidden, why it matters, how to fix.
triggers:
  - finding
  - report
---

# Write a finding

Report one finding per problem with the `cyber_report_finding` tool, as soon as you have confirmed it.

| Field | What to write |
| --- | --- |
| `title` | What is wrong, in plain words: "Environment file is publicly readable", not the name of a check. |
| `severity` | `critical`, `high`, `medium`, `low`, or `info`. See below. |
| `confidence` | `confirmed` (you saw it yourself), `likely` (strong signs, not proven), `needs_review` (a person should check). |
| `location` | The URL, or the host and port, or a phrase such as "All pages". |
| `summary` | One or two sentences: what anyone on the internet can see or do. |
| `evidence` | The request and the part of the answer that shows it, a few lines. Replace every secret value with dots. |
| `impact` | Why it matters: what someone could do with it. |
| `remediation` | How to fix it, as numbered steps a developer can follow. |
| `confidence_note` | How sure you are and why, in one sentence. |

## Severity

- **critical**: anyone can read secrets or take over data or accounts now. Example: a settings file with passwords is public.
- **high**: a serious weakness that needs one more step or some luck. Example: an admin page opens without signing in.
- **medium**: weakens protection of visitors or makes another attack easier. Example: the session cookie lacks `Secure` and `HttpOnly`.
- **low**: a missing safeguard with limited effect. Example: old TLS versions are still accepted.
- **info**: worth knowing, no direct risk. Example: the server tells its exact version.

When in doubt between two levels, choose the lower one and say why in `confidence_note`.

## Rules

- Report only what you looked at yourself. A tool's result alone is a lead.
- Never put a secret value, a password, a key, a token, or personal data into any field. Show its name and hide its value: `DB_PASSWORD=••••••••`. The server hides what it recognizes as well, but do not rely on it.
- Do not report the same problem twice. Many pages with the same missing header are one finding with the location "All pages".
- Write for the owner of the site. No jargon without a short explanation.
