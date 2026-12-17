# Blustone Chat observability

Chat emits structured Docker log events. Alloy selects the Chat Compose project and the opted-in `bot` container, filters for the metrics schema, and forwards those events to Loki. Grafana queries Loki with LogQL, using the same design as Platform-V's production analytics.

| Signal | What it measures |
| --- | --- |
| Service health | A 30-second heartbeat with readiness, Discord and Platform-V connectivity, advisory AI state, connected bots, active scenes and feedback queue depth |
| Discord deliveries | Successful and failed hunter scene messages and Natara conversational replies, with send latency |
| OpenAI requests | Individual Responses API requests, including tool rounds and retries, with outcomes, status codes, latency and reported input, cached and output tokens |
| Platform-V requests | Bridge call outcomes and latency by route family, with readiness probes marked separately |

Only these structured events are forwarded. They contain no Discord identifiers, prompts, replies, feedback text, account records, resource IDs, credentials or exception bodies. Loki keeps only the static `job` and `service_name` labels for Chat's queries. Normal Docker logs and scene transcripts keep their existing storage and retention. Loki retention is configured on the receiving server.

## Enable collection on the Chat host

Use the overlay with the Compose files already used to run Chat. This starts Alloy alongside Chat. Grafana and Loki run externally.

```sh
export COMPOSE_PROJECT_NAME=YOUR_EXISTING_CHAT_PROJECT
export CHAT_DOCKER_SOCKET_GID="$(stat -c %g /var/run/docker.sock)"
export CHAT_ALLOY_DATA_DIR=/srv/blustone-chat/alloy
export CHAT_LOKI_PUSH_URL=https://YOUR_PRIVATE_LOKI_INGRESS/loki/api/v1/push
sudo install -d -m 0750 -o 473 -g 473 "$CHAT_ALLOY_DATA_DIR"
docker compose -f compose.yaml -f compose.analytics.yaml config --quiet
docker compose -f compose.yaml -f compose.analytics.yaml up -d --build bot alloy
```

If Chat and Loki live on separate VMs, Alloy needs a private route to the Loki write endpoint from inside its container. The existing Platform-V default, `http://loki:3100`, is internal to its Compose network. Use a private, access-controlled route to that service. The Grafana UI URL is for dashboard access. The overlay publishes no ports. Alloy's Docker socket mount requires operator-level trust even with a read-only filesystem mount.

## Import and verify

1. Import [blustone-chat.json](blustone-chat.json) into external Grafana and select the Loki data source. If provisioning the file alongside Platform-V dashboards, substitute the existing Loki data source UID for `${DS_LOKI}` in the provisioned copy.
2. In Grafana Explore, run `{job="blustone-chat"} | json`. Expect `service_health` within about 30 seconds after startup, plus request and delivery events as the service is used.
3. If the panel is empty, check `docker compose -f compose.yaml -f compose.analytics.yaml logs --tail 100 alloy` and confirm that the container can reach the private Loki endpoint. An empty heartbeat panel can indicate a stopped bot or a break in collection. The five-minute count panels show activity in rolling windows.

To pause forwarding, stop only the `alloy` service. Chat continues running independently.
