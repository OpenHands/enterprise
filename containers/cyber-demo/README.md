# Cyber: a security test on one machine

A way to see the scope gateway and the test sandbox's commands work, without a cluster, a model, or a real
website. It runs a test against [OWASP Juice Shop](https://owasp.org/www-project-juice-shop/), a site built
to be insecure, on a Docker network that has no route to the internet.

It shows:

- the app's migrations creating the Cyber tables;
- the run guard approving a test of a local test domain, and only of one;
- the gateway letting the sandbox read the target, and refusing another host, a request that is not a
  read, and everything after the test is stopped;
- the four sandbox commands (`scope-curl`, `scope-crawl`, `scope-checks`, `scope-tls`) with their real
  tools.

It does not run the agent: there is no agent server and no model in it. `seed.py` stands in for the app
and the person (add the domain, confirm authorization, start and stop the test).

## What is in it

| Container | What it is |
| --- | --- |
| `target` | Juice Shop 20.5.0 (MIT), reachable only as `shop.test` on the demo's `site` network |
| `gateway` | The scope gateway, built from `containers/cyber-gateway/Dockerfile` |
| `sandbox` | The testing tools and the scope commands, built from `containers/cyber-sandbox/Dockerfile` on a small base image instead of the agent server |
| `db` | PostgreSQL for the gateway, empty until the migrations run |

They are on two networks that are marked `internal`: Docker gives them no route out, and nothing is
published to the host. The sandbox shares a network with the gateway only, so it reaches the target only
through the gateway, as a security test's sandbox does in a cluster. `shop.test` is a reserved name that
cannot exist on the internet.

## Run it

You need Docker. Building downloads the base images, the two tools and the check templates; after that the
demo needs no network.

```bash
containers/cyber-demo/run.sh
```

`run.sh` builds the images, applies the migrations, starts a test, runs each command, stops the test and
shows that the gateway then refuses the sandbox. The checks are paced at three requests a second, so the
whole run takes about forty minutes; `CYBER_DEMO_CHECKS=known-issues containers/cyber-demo/run.sh` runs
one group and takes about ten. Look at the results with:

```bash
docker compose -f containers/cyber-demo/docker-compose.yml exec sandbox sh -c 'ls -l /tmp/cyber; head /tmp/cyber/pages.txt'
```

Remove everything afterwards:

```bash
docker compose -f containers/cyber-demo/docker-compose.yml down --volumes
```

## Rules for this demo

- **Do not point it at anything else.** The target is `shop.test` and nothing more. A local test only
  passes the run guard when the name ends in `.test` or `.localhost` and resolves to private addresses, the
  gateway then connects only to private addresses, and the network has no route out. Keep all three.
- **Do not attach these containers to another network** and do not publish their ports.
- **Nothing here is for a deployment.** `CYBER_LOCAL_TEST_HOSTNAMES` makes the app and the gateway refuse
  to start anywhere that is not a local address, and the chart refuses to render it.
- The database password in the compose file protects nothing: the database holds made-up rows and only
  this network reaches it.
