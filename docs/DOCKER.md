# Docker

The app runs as one container that fetches MBTA data and sends it to TRMNL. It needs no open ports.

## Run it locally

```bash
cp .env.example .env    # then add your keys
docker compose up -d --build
```

Run only one copy per TRMNL plugin. Several copies share the same rate limit and block each other.

## Deploy to a server

```bash
scripts/deploy.sh             # update the code on foundry2.gemini
scripts/deploy.sh --config    # also replace config/config.json
scripts/deploy.sh other-host  # use another server
```

The app lives in `/opt/trmnl-mbta`. Before the first deploy, create that folder and its `.env`:

```bash
ssh -t HOST 'sudo install -d -o $USER -g $USER /opt/trmnl-mbta'
```

Deploys never touch `.env`. If the new version doesn't start, the previous image is restored.

## Everyday commands

Run these on the server.

| Task | Command |
|---|---|
| Status and health | `docker ps --filter name=trmnl-mbta` |
| Follow the log | `docker logs -f trmnl-mbta` |
| Apply a changed `config/config.json` | `docker restart trmnl-mbta` |
| Apply a changed `.env` | `cd /opt/trmnl-mbta && docker compose up -d` |
| Stop | `docker stop trmnl-mbta` |

The container is `healthy` while updates get through, and `unhealthy` if none has succeeded for
20 minutes. `docker logs` then shows why.
