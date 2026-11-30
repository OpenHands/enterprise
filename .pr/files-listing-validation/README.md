# Workspace file listing validation

The tested Enterprise router is from `f725adae`. The Canvas timeout change
is `OpenHands/OpenHands@84c5fee0`. The Docker tests run on Linux ARM64.

The probe sends real HTTP requests through Traefik 3.3.1, Uvicorn, the Enterprise
`/files` router, and Agent Server 1.64.1. It replaces conversation and sandbox
discovery with deterministic fixtures. A loopback proxy controls response timing
and switches between two real agent-server processes for the session-key test.

The paired baseline uses the router from `76bc09fc`. Both images use the same
dependencies. The paired run uses a 20,000-file workspace and 51 requests. The
larger run uses one initial request with 240 trailing refreshes and a 250,000-file
workspace. The sustained test schedules 240 requests at 40/s. A separate burst
uses four Uvicorn workers.

The 502s in the report are expected. The recovery test injects one upstream 503.
In the rotation test, the new agent-server rejects one old-key scan shared by
32 requests that arrived before rotation. All 64 post-rotation requests must
return the new file while the previous session's scan is still pending.

The slow test holds each completed upstream response for 35 seconds. It checks
that the second response comes back through the local ingress before the
85-second Enterprise deadline and includes `fresh.txt`.

## Reproduce from the repository root

```bash
docker build -f - -t enterprise-files-probe . <<'DOCKERFILE'
FROM traefik:v3.3.1 AS ingress
FROM ghcr.io/openhands/enterprise-server:sha-5b08be3
COPY --from=ingress /usr/local/bin/traefik /usr/local/bin/traefik
COPY --chown=openhands:openhands openhands/app_server/app_conversation/app_conversation_router.py /app/openhands/app_server/app_conversation/app_conversation_router.py
DOCKERFILE

docker run --rm -e OPENHANDS_SUPPRESS_BANNER=1 \
  -v "$PWD/.pr/files-listing-validation:/probe:ro" \
  --entrypoint /app/.venv/bin/python enterprise-files-probe /probe/stress_probe.py --slow

baseline_dir=$(mktemp -d)
git show 76bc09fc8647e2b7feedee11b9c4501858481df6:openhands/app_server/app_conversation/app_conversation_router.py \
  > "$baseline_dir/app_conversation_router.py"
docker build -f - -t enterprise-files-baseline "$baseline_dir" <<'DOCKERFILE'
FROM enterprise-files-probe
COPY --chown=openhands:openhands app_conversation_router.py /app/openhands/app_server/app_conversation/app_conversation_router.py
DOCKERFILE

docker run --rm -e OPENHANDS_SUPPRESS_BANNER=1 \
  -v "$PWD/.pr/files-listing-validation:/probe:ro" \
  --entrypoint /app/.venv/bin/python enterprise-files-baseline /probe/stress_probe.py --baseline
```
