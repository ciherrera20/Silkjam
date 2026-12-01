# Silkjam

Silkjam orchestrates on-demand Minecraft servers behind a TCP proxy. It starts
backends when players join, manages server and RCON ports, tracks server status,
and can proxy Simple Voice Chat UDP traffic.

## Quick start

Docker Compose is the supported way to run Silkjam locally.

```bash
cp .env.sample .env
docker compose up --build
```

The sample configuration uses `mc.localhost`, exposes the API on
`http://localhost:8500`, Minecraft on TCP port `25565`, and Simple Voice Chat
on UDP port `24454`. `CADDY_TLS=tls internal` uses a local certificate; trust
Caddy's local CA if you want browsers to accept it.

Runtime data is stored under `DATA_VOLUME` (by default `./volumes/data` in the
sample). On first start Silkjam creates `config.json` there. Edit that file to
add backend servers and routes, then preview and reload through the API (see below).
Reload validates the file without rewriting it or filling in defaults on disk.

## Configuration

Environment variables configure the container and public endpoints:

| Variable | Purpose |
| --- | --- |
| `DOMAIN` | Minecraft and HTTPS domain, for example `mc.example.com`. |
| `MINECRAFT_PORT` | Host TCP port mapped to the default proxy port. |
| `VOICECHAT_PORT` | Host UDP port for Simple Voice Chat; it must match the proxy's `voice_port`. |
| `API_PORT` | Host port mapped to the internal API port 8000. |
| `MANAGEMENT_ALLOWED_HOSTS` | Comma-separated management hostnames/IPs; defaults to `localhost,127.0.0.1`. Does not change network binding. |
| `MANAGEMENT_ALLOWED_ORIGINS` | Comma-separated browser origins, including scheme and port. Compose defaults match `API_PORT`; override for other SSH forwarding ports or local DNS names. |
| `CADDY_TLS` | Set `tls internal` for local development; leave empty for Caddy's public certificate handling. |
| `DATA_VOLUME`, `CADDY_VOLUME` | Persistent host paths or named volumes for Silkjam and Caddy data. |
| `SERVER_PORTS` | Inclusive internal allocation range, such as `40000:45000`. |
| `DEBUG` | Set to `true` for verbose logs. |
| `PUID`, `PGID` | UID and GID used for mounted runtime data. |

`config.json` contains `proxy_listing` and `server_listing`. A proxy maps
subdomains to backends; the empty subdomain (`""`) is the base domain. Set
`voice_port` to enable its UDP listener. `voice_ip_binding` defaults to `true`
and accepts voice datagrams only from a player's Minecraft TCP source IP; set it
to `false` for deployments where TCP and UDP legitimately use different client
IPs.

Server entries control sleep, backups, and `jvm_flags` (default: `-Xmx2G`).
A sleep timeout of `null` disables idle sleep and starts the server automatically.
Backup `clock` selects gameplay or real time; `backup_when_running` accepts
`"disabled"` or an object with `mode: "rcon_flush"` or `mode: "restart"` to back up
while running or restart to archive offline, respectively.
When a backend has exactly one voice-enabled proxy, Silkjam automatically sets
its public `voice_host` to `DOMAIN:voice_port`.

For example:

```json
{
  "proxy_listing": {
    "public": {
      "port": 25565,
      "voice_port": 24454,
      "voice_ip_binding": true,
      "enabled": true,
      "subdomains": {"": "survival", "play": "survival"}
    }
  },
  "server_listing": {
    "survival": {
      "sleep_properties": {"timeout": 300, "motd": null},
      "backup_properties": {
        "interval": 60,
        "max_backups": 5,
        "strategy": "exponential",
        "enabled": true,
        "clock": "gameplay",
        "backup_when_running": "disabled"
      },
      "jvm_flags": ["-Xmx2G"],
      "enabled": true
    }
  }
}
```

Observed server versions are cached in each server's `silkjam-state.json`, not
configured in `config.json`. Servers with unknown versions start to discover them.

## Applying configuration while running

The API is unauthenticated. Keep it on loopback and use SSH forwarding for remote
administration; do not expose it publicly or on a LAN without authentication.
Caddy blocks public `/api/*` requests. Host/origin checks are not authentication.

API documentation is at `http://localhost:8500/api/docs`. Endpoints:

| Method and path | Purpose |
| --- | --- |
| `GET /api/v1/config` | Accepted desired configuration with defaults, plus revision. |
| `GET /api/v1/config/file` | Raw disk contents as text, even if invalid/unapplied; `ETag` is its fingerprint. |
| `GET /api/v1/config/status` | Resource health, pending changes/restarts, and unapplied file edits. |
| `POST /api/v1/config/preview` | Preview the disk file with no body, or a submitted JSON candidate; no side effects. |
| `POST /api/v1/config/reload` | Accept the current disk file without rewriting; optional `If-Match` revision. |
| `PUT /api/v1/config` | Submit a complete JSON configuration; required `If-Match` revision. Persist atomically before applying. |

Status `pending_changes` lists outstanding work, including settings awaiting the
next server start; completed changes disappear. Resource health remains under
`runtime`. `unapplied_file_changes` detects exact file-byte changes, including
whitespace, since the last accepted load or save.

For manual edits:

```bash
curl -X POST http://localhost:8500/api/v1/config/preview
curl -X POST http://localhost:8500/api/v1/config/reload
curl http://localhost:8500/api/v1/config/status
```

For API edits, obtain `revision` from `GET /api/v1/config`, edit its `config` object,
then send **only that object** as the request body:

```bash
curl -X PUT http://localhost:8500/api/v1/config \
  -H 'Content-Type: application/json' \
  -H 'If-Match: <revision>' \
  --data-binary @candidate.json
```

HTTP 202 means accepted, not ready: Silkjam applies resource changes in the
background. Check `/status` for progress and failures. Disabling/removing a backend
stops it gracefully without deleting files or backups. JVM flags and voice-host
changes take effect on its next start.

Revisions identify normalized configuration content. Stale revisions or API saves
over unapplied file edits return 409; reload manual edits before saving through
the API. Avoid editing the file during API saves. After resolving a resource
failure, reload to retry it. To swap occupied proxy ports, disable their owners first.

For browser access through a custom hostname or SSH forwarding port, update both
`MANAGEMENT_ALLOWED_HOSTS` and `MANAGEMENT_ALLOWED_ORIGINS` (full scheme, host,
and port). These allowlists do not change network binding.

## Management controls and streams

One-shot `POST /api/v1/backends/{name}/start`, `/stop`, and `/restart` actions
return 202 with an operation ID. Proxies support `POST /api/v1/proxies/{name}/restart`
only. Stop does not prevent a later automatic wakeup; use configuration
`enabled: false` for lasting shutdown. Restarts disconnect players.

Follow `/api/v1/events` for management progress; `/config/status` includes active
operations, bounded recent results, and `runtime.event_watermark` for snapshot/replay
coordination. EventSource reconnects use `Last-Event-ID`; a `gap` requires refreshing
status. Streams and operation history are in-memory, not durable audit logs.

`GET /api/v1/backends/{name}/logs?tail=200&q=error` replays recent matching console
Java stdout/stderr lines and follows live output over SSE, without Silkjam prefixes
or lifecycle messages. `q` is a case-insensitive literal substring,
not regex; unmatched stack-trace lines are omitted. Change filters with a fresh
subscription. Console history survives Java restarts but not Silkjam restarts;
archived Minecraft logs are not included.

List archives with `GET /api/v1/backends/{name}/backups`, then download one using
`GET /api/v1/backends/{name}/backups/{filename}`. Listings include UTC creation time,
gameplay ticks/seconds, and size. Configured disabled backends remain readable.
All management routes require the same loopback/SSH isolation described above.

## Development control panel

A separate localhost-only NiceGUI client can exercise the management API:

```bash
uv run --group dev-ui python -m tools.dev_panel --api-url http://127.0.0.1:8500
```

Open `http://127.0.0.1:8080` (use `--port` to change it). For a remote service,
SSH-forward its API port first; run the panel locally. NiceGUI dependencies are
optional and are not installed in production. Do not expose this unauthenticated
panel outside loopback: it can control whichever API you configure.

The panel provides resource controls, live Java stdout/stderr with literal filters,
backup downloads, and a JSON configuration editor. Preview the exact draft before
saving; revision conflicts preserve the draft. Loading accepted JSON explicitly
replaces it. Disk preview/reload are separate controls. Stop remains one-shot, not
a persistent disable. Reconnecting/gap notices indicate stale or missing history;
archived logs, RCON, file management, and auth are not implemented.

Run panel checks with `uv run --group dev-ui pytest test/test_dev_panel.py` and
`uv run --group dev-ui mypy app/backend tools/dev_panel`. Java logs remain mirrored
to container output for now, until the frontend console is in regular use.

## Production deployment

Set `DOMAIN` to a public DNS name pointing at the host, use persistent volumes,
and leave `CADDY_TLS` unset so Caddy can obtain and renew certificates. Publish
TCP ports 443 and 25565 and the configured UDP voice port through your firewall
and container runtime. Ensure the configured ownership (`PUID`/`PGID`) can read
and write the data and Caddy volumes.

Review `config.json` routes and keep `DEBUG=false` unless diagnosing an issue.

Run exactly one Uvicorn worker. Do not use multiple workers or development
auto-reload against live Minecraft worlds: each process would own an orchestrator.
For direct Python development, set `DOMAIN` and `DATA_ROOT`, then run:

```bash
uv run uvicorn --app-dir app backend.apps.api.main:app --host 127.0.0.1 --port 8000
```

## Development commands

Use uv for local checks outside the container:

```bash
uv sync
uv run ruff format app test
uv run ruff check app test
uv run mypy app/backend
uv run pytest
```

See [TODO.md](TODO.md) for planned work and completed historical milestones.
