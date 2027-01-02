# Scope gateway: handoff notes

The only way out of a security test's sandbox. It is a separate process (`python -m server.cyber.gateway`)
in its own image (`containers/cyber-gateway`), built on mitmproxy with one addon. A test's limits hold
because of this process and the sandbox's network policy, not because the agent is asked to keep them.

## What it enforces

Every connection and every request is checked. Anything the rules do not allow is refused with `403` (or
`429` for pace) and the reason in the `X-Scope-Gateway-Refusal` header.

| Rule | How |
| --- | --- |
| The caller is a running test | The proxy credential (`Proxy-Authorization: Basic <run id>:<token>`) must match a run whose status is active; only the token's digest is stored. Unless the test is a local one, the connection must also come from the address of that run's sandbox pod, as the Runtime API reports it. Any lookup failure refuses. |
| Only the verified hostname | The tunnel's host, the request's host and the `Host` header must all equal the run's hostname. Redirects and links to other hosts are refused like any other request to them. |
| Only the web | `http` on port 80 and `https` on port 443. No other ports, no raw TCP, no WebSocket, no HTTP/3. |
| Only reading | `GET`, `HEAD` and `OPTIONS`. Upgrade requests are refused. |
| No private addresses | The gateway resolves the hostname itself, refuses private, loopback and link-local addresses (a local test is the reverse: only such addresses), and connects to the address it checked. |
| A conservative pace | 3 requests a second with a burst of 9, per test. |
| Little data | 5 MB per answer and 500 MB per test. A longer answer is cut. |
| Stop means stop | Once a second the gateway looks at each test it is serving; a test that is no longer active is refused and its open connections are closed. |
| The verification still holds | Every ten minutes a running test's DNS record is checked again. A record that is gone ends the test; a lookup that fails does not. |
| A time limit | A test ends after two hours. |

It also answers two addresses itself, for the sandbox's commands: `http://scope-gateway.internal/scope`
(the test's hostname and limits) and `/tls` (the site's certificate and accepted TLS versions, which a tool
behind an inspecting proxy cannot see).

## Where the parts are

| Part | Place |
| --- | --- |
| The rules, with no I/O | `policy.py` |
| The mitmproxy addon that applies them | `addon.py` |
| Reading a site's certificate and TLS versions | `tls_facts.py` |
| Start-up and settings | `__main__.py` |
| The credential and the files a sandbox is given | `server/cyber/launch.py` |
| The run record | `storage/cyber.py`, `storage/cyber_store.py` |
| The image | `containers/cyber-gateway/Dockerfile` |
| Deployment (off by default) | the chart repository: `templates/cyber-gateway.yaml`, values `global.cyberGateway` |
| Tests | `tests/unit/server/cyber/gateway/` |
| A local run against a vulnerable target | `containers/cyber-demo/` |

## What it needs around it

The gateway is one of three controls. Without the other two a test is not limited:

1. **The start checks** (`server/cyber/safety/run_guard.py`): no run exists for an unverified or
   unauthorized domain, so no credential exists for it.
2. **The sandbox's network policy**: pods of the Cyber egress group may reach the gateway, cluster DNS, the
   ingress controller and the model proxy, and nothing else. The chart renders that policy and leaves the
   group out of the general sandbox policy. Policies add up, so any other policy an operator has that
   selects sandbox pods and allows the internet must exclude the group as well. **This has to be checked in
   each cluster before Cyber is turned on there.**
3. **This gateway.**

Settings: `CYBER_GATEWAY_LISTEN_HOST`, `CYBER_GATEWAY_LISTEN_PORT`, `CYBER_GATEWAY_CONFDIR` (the folder with
the gateway's CA, which may be read-only), and the app's own database and Runtime API settings. The app
needs `CYBER_SANDBOX_SPEC_ID`, `CYBER_EGRESS_GROUP`, `CYBER_GATEWAY_PROXY_URL` and `CYBER_GATEWAY_CA_PEM`.

`CYBER_LOCAL_TEST_HOSTNAMES` stands in for DNS verification on a developer's machine. The app and the
gateway refuse to start with it unless the app's own address is local and every listed name ends in `.test`
or `.localhost`, and the chart refuses to render it.

## What is recorded

Audit events for a refused start, a started, stopped and ended test. Per test: counts of requests allowed
and refused, stored every ten seconds. No URL, header or body of a request or an answer
is logged or stored by the gateway.

## How to change it

- **A limit** (pace, sizes, methods, ports): constants in `policy.py`. Loosening one changes what a test
  may do to someone's site: it needs the same approval as a new kind of check.
- **A rule**: add the decision to `policy.py` with a test in `test_policy.py`, then apply it in `addon.py`
  with a test in `test_addon.py`. Keep `policy.py` free of I/O.
- **mitmproxy**: pinned in the `cyber-gateway` dependency group of `pyproject.toml`. Lock with the
  repository's pinned uv version.

## Known limits and risks

- **One replica.** Pace and data limits are counted in memory. Two replicas would each allow the full pace.
  The chart runs one; scaling needs shared counters.
- **A restart forgets** the request counts since the last save (up to ten seconds) and how much each test
  has read so far, and closes open connections. Tests continue with their credential.
- **Shared outbound addresses.** Test traffic leaves from the cluster's usual addresses unless the gateway
  is given its own. A site owner sees the `User-Agent` the sandbox commands send, which names the test.
- **A site behind a content delivery network is tested through it.**
- **The site's certificate is not verified** (`ssl_insecure`), so that a broken certificate can be reported
  as a finding instead of ending the test. The gateway still connects only to the address it checked.
- **DNS answers are trusted.** The hostname is resolved through the cluster's resolver at connection time.
- **The pod check depends on the Runtime API's pod identity** and on pod addresses not being reused within
  fifteen seconds.
- **Not yet checked**: the gateway in a cluster, with the network policy and the pod check. The local demo
  runs it with the local-test setting, where the pod check is skipped.

## Open questions

- Who owns the gateway, its CA and the network policy in production?
- Should the gateway get its own outbound address, so site owners can allow or recognize it?
- Is a per-request record (method, path, status) wanted for the user, and how long would it be kept?
