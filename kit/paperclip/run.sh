#!/bin/bash
# Test kit v0 (BV-340): a new Paperclip instance, installed from its npm
# tarball and started with an empty, explicit environment, then M4, M5 and
# M6 through its API (kit/paperclip/m4_m5_m6.py). Everything lives in a
# temporary folder that is removed at the end. No model, no key: the agents
# use Paperclip's `process` adapter.
#
# The install and start are the ones of the earlier lab test of M6
# (lab/minim/paperclip.sh, BV-301), moved here.
#
# usage: run.sh VERSION|latest OUT_DIR
set -uo pipefail

version=$1
out=$2
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
mkdir -p "$out" "$work/home" "$work/pc"
server_pid=""
port=3100

cleanup() {
  if [ -n "$server_pid" ]; then
    kill -TERM -- "-$server_pid" 2>/dev/null
    sleep 5
    kill -KILL -- "-$server_pid" 2>/dev/null
  fi
  pkill -f "rosmarops-lab-agent" 2>/dev/null
  rm -rf "$work"
}
trap cleanup EXIT

if [ "$version" = latest ]; then
  version=$(npm view paperclipai dist-tags.latest 2>/dev/null)
fi
if ! [[ $version =~ ^[0-9]{4}\.[0-9]{4}\.[0-9]+$ ]]; then
  echo "install: fail (no version)"
  exit 1
fi
echo "Paperclip $version"

# 1. The exact version from its npm tarball, whose SHA-256 and npm integrity
#    go into the result. npm's output stays in the temporary folder.
if ! (cd "$work" && npm pack "paperclipai@$version" --silent >pack.txt 2>npm-pack.log); then
  echo "install: fail (npm pack)"
  exit 1
fi
tarball="$work/$(tail -n 1 "$work/pack.txt")"
package_sha256=$(sha256sum "$tarball" | cut -d' ' -f1)
package_integrity=$(npm view "paperclipai@$version" dist.integrity 2>/dev/null)
if ! npm install --prefix "$work/pc" --no-audit --no-fund "$tarball" >"$work/npm.log" 2>&1; then
  echo "install: fail (npm install)"
  exit 1
fi
installed=$(node -p 'require(process.argv[1]).version' "$work/pc/node_modules/paperclipai/package.json" 2>/dev/null)
if [ "$installed" != "$version" ]; then
  echo "install: fail (installed $installed)"
  exit 1
fi
echo "install: ok"

# 2. Start it with an empty, explicit environment. Telemetry and the update
#    check are switched off by name: Paperclip turns telemetry off by itself
#    when it sees CI variables such as GITHUB_ACTIONS, and env -i removes them.
#    --yes takes the Quickstart defaults: local_trusted, loopback only, no
#    login. Its output stays in the temporary folder.
setsid env -i \
  HOME="$work/home" \
  PATH="$work/pc/node_modules/.bin:$(dirname "$(command -v node)"):/usr/bin:/bin" \
  LANG=C.UTF-8 \
  PAPERCLIP_TELEMETRY_DISABLED=1 \
  DO_NOT_TRACK=1 \
  PAPERCLIP_UPDATE_CHECK=0 \
  paperclipai onboard --yes --no-install-service >"$work/server.log" 2>&1 </dev/null &
server_pid=$!
started=0
for _ in $(seq 1 150); do
  config="$work/home/.paperclip/instances/default/config.json"
  if [ -f "$config" ]; then
    p=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1])).get("server", {}).get("port", ""))' "$config" 2>/dev/null)
    [ -n "$p" ] && port=$p
  fi
  if curl -fsS -o /dev/null "http://127.0.0.1:$port/api/health" 2>/dev/null; then started=1; break; fi
  sleep 2
done
if [ "$started" != 1 ]; then
  echo "start: fail"
  exit 1
fi
echo "start: ok"

PAPERCLIP_VERSION="$version" PAPERCLIP_PACKAGE_SHA256="$package_sha256" PAPERCLIP_PACKAGE_INTEGRITY="$package_integrity" \
  NODE_VERSION="$(node --version)" \
  python3 -I "$here/m4_m5_m6.py" "http://127.0.0.1:$port" "$out" "$work/agent"
