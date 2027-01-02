---
name: cyber-run-checks
description: The tools of a Cyber security test and how to run them - scope-curl, scope-crawl, scope-checks, scope-tls. Read this before sending any request to the site.
triggers:
  - security test
  - check
  - scan
---

# Run the checks of a security test

The sandbox has four commands. Each one sends its requests through the scope gateway, with the pace and the limits already set. Use them as they are: do not pass your own proxy, rate, or template options, and do not call `curl`, `katana`, or `nuclei` directly.

```bash
HOST=$(cat /dev/shm/openhands-cyber/scope)
```

## 1. Discover

```bash
scope-curl -sS -I "https://$HOST/"            # does it answer, what does it redirect to
scope-crawl                                   # map the pages; writes /tmp/cyber/pages.txt
scope-checks technologies                     # what the site is built with
```

`scope-crawl` follows links on the hostname only, a few levels deep, and never fills in forms. Read `/tmp/cyber/pages.txt` and group the pages (public pages, sign-in, admin, API, files).

A redirect to another hostname is the end of that path. Note it; do not follow it.

## 2. Check

```bash
scope-checks exposures          # files that should not be public: settings, backups, keys
scope-checks misconfiguration   # directory listings, debug pages, open admin pages
scope-checks known-issues       # known problems of the software found by "scope-checks technologies"
scope-tls                       # certificate, its expiry, and accepted TLS versions
scope-curl -sS -D - -o /dev/null "https://$HOST/"   # security headers and cookies
```

Each `scope-checks` run writes its results to `/tmp/cyber/<name>.jsonl`, one JSON object per line. A result is a lead, not a finding: look at it yourself with `scope-curl` before you report it.

Headers to look at on the main pages: `Strict-Transport-Security`, `Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options` or `frame-ancestors`, `Referrer-Policy`. Cookies that carry a session should have `Secure` and `HttpOnly`.

## 3. When a request is refused

The gateway answers `403` (or `429` when you go too fast) and names the reason in the `X-Scope-Gateway-Refusal` header and in the body (for example `host_out_of_scope`, `method_not_allowed`, `rate_limited`, `test_ended`).

- `rate_limited`: wait a few seconds and continue. Do not retry in a loop.
- `test_ended`: the test was stopped or the domain is no longer verified. Stop, and tell the person.
- Anything else: that request is outside this test. Move on.

## 4. Keep it small

- Read what you need to confirm a problem, not the whole file. `scope-curl -r 0-2047` reads the first 2 KB.
- Never save a file that contains secrets or personal data. Note where it is and what kind of data it holds.
- Work files go in `/tmp/cyber`.
