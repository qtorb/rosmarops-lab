#!/bin/bash
# Test kit v0 (BV-338 part B): starts a new n8n self-hosted instance in Docker,
# the latest version published on npm (dist-tag «latest»), with made-up data
# and nothing kept: no volume, a random encryption key, listening on
# 127.0.0.1 only. Runs kit/n8n/m5_m6.py (default) or kit/n8n/m1_m4.py
# against it, then removes the container.
#
# m1_m4 needs n8n to reach the fake model, the test server and the mail
# server that m1_m4.py starts on this machine's 127.0.0.1: for it, the
# container uses the machine's network and n8n listens on 127.0.0.1 only.
#
# usage: run.sh OUT_DIR [m5_m6|m1_m4]
set -uo pipefail

out=$1
script=${2:-m5_m6}
case "$script" in m5_m6|m1_m4) ;; *) echo "unknown test $script"; exit 1 ;; esac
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
if [ "$script" = m1_m4 ]; then
  network=(--network host -e N8N_LISTEN_ADDRESS=127.0.0.1 -e N8N_PORT="$port")
else
  network=(-p "127.0.0.1:$port:5678")
fi
docker run -d --name "$name" "${network[@]}" \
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

N8N_IMAGE="$image" N8N_IMAGE_DIGEST="$digest" python3 -I "$here/$script.py" "http://127.0.0.1:$port" "$out"
