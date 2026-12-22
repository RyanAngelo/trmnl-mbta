#!/bin/bash
# Install or update the app's container on a Docker host over SSH. See docs/DOCKER.md.
# Usage: scripts/deploy.sh [--config] [host]
set -euo pipefail

HOST=foundry2.gemini
KEEP_CONFIG=1
for arg in "$@"; do
    case $arg in
        --config) KEEP_CONFIG=0 ;;
        -*) echo "Usage: scripts/deploy.sh [--config] [host]" >&2; exit 2 ;;
        *) HOST=$arg ;;
    esac
done

cd "$(dirname "$0")/.."
[ -z "$(git status --porcelain --untracked-files=no)" ] || echo "Note: deploying uncommitted changes"
echo "Deploying $(git rev-parse --short HEAD) to $HOST..."

# Send only the files the image needs, so local secrets such as .env are never uploaded
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
COPYFILE_DISABLE=1 tar czf "$WORK/bundle.tgz" --exclude __pycache__ --exclude '*.egg-info' \
    --exclude .DS_Store Dockerfile docker-compose.yml .dockerignore .env.example \
    requirements.txt cli.py src config
BUNDLE=$(ssh "$HOST" 'f=$(mktemp) && cat > "$f" && echo "$f"' < "$WORK/bundle.tgz")

ssh "$HOST" bash -s -- "$BUNDLE" "$KEEP_CONFIG" <<'REMOTE'
set -euo pipefail
BUNDLE=$1 KEEP_CONFIG=$2
trap 'rm -f "$BUNDLE"' EXIT
cd /opt/trmnl-mbta
if [ ! -f .env ]; then
    echo "Create /opt/trmnl-mbta/.env first (see .env.example), then deploy again." >&2
    exit 1
fi

EXCLUDE=(--exclude .env)
if [ "$KEEP_CONFIG" = 1 ] && [ -f config/config.json ]; then
    EXCLUDE+=(--exclude config/config.json)
fi
rm -rf src  # so files deleted from the repo don't linger
tar xzf "$BUNDLE" "${EXCLUDE[@]}"

# Build and check the new image while the current container keeps running
docker image inspect trmnl-mbta >/dev/null 2>&1 && docker tag trmnl-mbta trmnl-mbta:previous
roll_back() {
    echo "The new version failed to start; restoring the previous one." >&2
    docker logs --tail 20 trmnl-mbta >&2 2>&1 || true
    if docker image inspect trmnl-mbta:previous >/dev/null 2>&1; then
        docker tag trmnl-mbta:previous trmnl-mbta
        docker compose up -d --no-build
    else
        docker compose down
    fi
    exit 1
}
docker compose build -q </dev/null
docker compose run --rm -T trmnl-mbta \
    python -c 'import cli; cli.safe_load_config()' </dev/null || roll_back

docker compose up -d --no-build
sleep 10
[ "$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' trmnl-mbta)" = "running 0" ] || roll_back
echo "trmnl-mbta is running. Follow the log with: docker logs -f trmnl-mbta"
REMOTE
