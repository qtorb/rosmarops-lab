#!/bin/bash
# Test kit v0 (BV-338 part B): starts a new n8n self-hosted instance in Docker,
# the latest version published on npm (dist-tag «latest»), with made-up data
# and nothing kept: no volume, a random encryption key, listening on
# 127.0.0.1 only. Runs kit/n8n/m5_m6.py against it, then removes the
# container.
#
# usage: run.sh OUT_DIR
set -uo pipefail

out=$1
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$out"
name=rosmarops-lab-n8n
port=5678

cleanup() { docker rm -f "$name" >/dev/null 2>&1; }
trap cleanup EXIT

version=$(npm view n8n dist-tags.latest 2>/dev/null)
if ! [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "could not read the latest n8n version"
  exit 1
fi
image="docker.n8n.io/n8nio/n8n:$version"
echo "n8n $version ($image)"
if ! docker pull -q "$image" >/dev/null; then
  image="n8nio/n8n:$version"
  docker pull -q "$image" >/dev/null || { echo "could not pull the n8n image"; exit 1; }
fi
digest=$(docker image inspect --format '{{index .RepoDigests 0}}' "$image")

# Telemetry, version checks, templates and banners off: the instance only
# talks to this machine. The secure cookie is off because the test speaks
# plain HTTP to 127.0.0.1.
docker run -d --name "$name" -p "127.0.0.1:$port:5678" \
  -e N8N_ENCRYPTION_KEY="$(openssl rand -hex 24)" \
  -e N8N_DIAGNOSTICS_ENABLED=false \
  -e N8N_VERSION_NOTIFICATIONS_ENABLED=false \
  -e N8N_TEMPLATES_ENABLED=false \
  -e N8N_PERSONALIZATION_ENABLED=false \
  -e N8N_HIRING_BANNER_ENABLED=false \
  -e N8N_SECURE_COOKIE=false \
  -e GENERIC_TIMEZONE=UTC \
  -e TZ=UTC \
  "$image" >/dev/null || { echo "could not start n8n"; exit 1; }

for _ in $(seq 1 90); do
  if curl -fsS "http://127.0.0.1:$port/healthz/readiness" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "http://127.0.0.1:$port/healthz/readiness" >/dev/null 2>&1 || { echo "n8n did not start"; exit 1; }

N8N_IMAGE="$image" N8N_IMAGE_DIGEST="$digest" python3 -I "$here/m5_m6.py" "http://127.0.0.1:$port" "$out"
