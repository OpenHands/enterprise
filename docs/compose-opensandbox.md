# Try OpenSandbox with Docker Compose

This overlay adds an [OpenSandbox](https://github.com/opensandbox-group/OpenSandbox)
server to the Compose stack, and the app starts every new sandbox through it.

Here OpenSandbox runs each sandbox as a plain container, on its `docker` runtime.
You can try the OpenHands integration on a laptop, including a Mac. You do not
get what OpenSandbox's microVMs add:

| | This overlay | OpenSandbox on Kubernetes |
| --- | --- | --- |
| Isolation | A container, like the default stack | A microVM for each sandbox |
| Pause | Freezes the container, which keeps its memory | Saves memory and disk, and frees both |
| Resume | On the same machine | On any node |
| Start | Boots the agent server | Restores a snapshot |

Don't use it to measure speed, density or security. The microVMs need Kubernetes
nodes with x86-64 and KVM. See "OpenSandbox backend" in
[`openhands/app_server/sandbox/README.md`](../openhands/app_server/sandbox/README.md).

## Start the stack

```bash
docker compose -f docker-compose.yml -f docker-compose.opensandbox.yml up --wait
```

You can add the overlay to a stack you already use. Conversations from before
keep their Docker sandboxes, and new ones start on OpenSandbox.

## Stop the stack

`docker compose down` pauses the sandboxes and leaves their containers, so they work
again after the next `up`. While the containers exist, Docker reports that the network
is still in use. To remove them, delete their conversations before you stop the stack,
or run:

```bash
docker rm -f $(docker ps -aq --filter label=opensandbox.io/id)
```

This removes every OpenSandbox container on the machine.

A restart of Docker or of the machine ends these sandboxes. Their conversations then
show an error, and you need to start new ones.

## Go back to Docker sandboxes

Start the stack without the overlay. Conversations that ran on OpenSandbox then
show as archived. They come back when you add the overlay again.

## Settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENSANDBOX_API_KEY` | `local-compose-opensandbox-key` | The key the app uses for the OpenSandbox server |

The OpenSandbox server has the Docker socket, like the app. It publishes no port.
