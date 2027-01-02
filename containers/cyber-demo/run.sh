#!/bin/sh
# Builds the demo, starts a security test of the local target and runs the
# sandbox's commands against it. See README.md. Run from any folder:
#   containers/cyber-demo/run.sh
set -eu
cd "$(dirname "$0")"

compose() { docker compose "$@"; }
in_sandbox() { compose exec -T sandbox "$@"; }

compose build gateway sandbox
compose up -d db target
compose --profile setup run --rm migrate
compose up -d gateway sandbox

# The gateway creates its CA on first start.
until compose exec -T gateway test -s /home/gateway/.mitmproxy/mitmproxy-ca-cert.pem; do
  sleep 1
done

# What the app does when a test starts: approve it, then give the sandbox
# the gateway's address with the test's credential, the hostname and the CA.
started=$(compose exec -T gateway python /demo/seed.py start | tail -n 1)
run_id=$(printf '%s' "${started}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
in_sandbox sh -c 'mkdir -p /dev/shm/openhands-cyber && chmod 700 /dev/shm/openhands-cyber'
printf '%s' "${started}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["proxy_url"], end="")' |
  in_sandbox sh -c 'cat > /dev/shm/openhands-cyber/proxy-url'
printf 'shop.test' | in_sandbox sh -c 'cat > /dev/shm/openhands-cyber/scope'
compose exec -T gateway cat /home/gateway/.mitmproxy/mitmproxy-ca-cert.pem |
  in_sandbox sh -c 'cat > /dev/shm/openhands-cyber/ca.pem'
echo "Test ${run_id} is running."

echo '--- the site answers through the gateway'
in_sandbox scope-curl -sS -o /dev/null -w '%{http_code}\n' http://shop.test/
echo '--- another host is refused'
in_sandbox scope-curl -sS -o /dev/null -w '%{http_code} %header{x-scope-gateway-refusal}\n' http://example.com/ || true
echo '--- a request that is not a read is refused'
in_sandbox scope-curl -sS -o /dev/null -w '%{http_code} %header{x-scope-gateway-refusal}\n' -X POST http://shop.test/ || true
echo '--- without the gateway there is no way to the target or anywhere else'
in_sandbox curl -sS --max-time 5 -o /dev/null http://shop.test/ || echo 'no route to the target'
in_sandbox curl -sS --max-time 5 -o /dev/null https://example.com/ || echo 'no route to the internet'

echo '--- discover'
in_sandbox scope-crawl
in_sandbox scope-checks technologies
echo '--- check'
# All groups together take about forty minutes at the test's pace. For a short run:
#   CYBER_DEMO_CHECKS=known-issues containers/cyber-demo/run.sh
for group in ${CYBER_DEMO_CHECKS:-exposures misconfiguration known-issues}; do
  in_sandbox scope-checks "${group}"
done
in_sandbox scope-tls || true
echo

echo '--- stop the test: the gateway cuts it off'
compose exec -T gateway python /demo/seed.py stop "${run_id}" | tail -n 1
sleep 2
in_sandbox scope-curl -sS -o /dev/null -w '%{http_code} %header{x-scope-gateway-refusal}\n' http://shop.test/ || true

echo 'Done. Results are in the sandbox under /tmp/cyber. Remove everything with:'
echo '  docker compose -f containers/cyber-demo/docker-compose.yml down --volumes'
