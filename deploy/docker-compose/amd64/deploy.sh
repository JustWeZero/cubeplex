#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) ;;
  *) echo "Requires Linux x86_64." >&2; exit 1 ;;
esac
export DOCKER_HOST=unix:///var/run/docker.sock
unset DOCKER_CONTEXT
if command -v docker-compose >/dev/null 2>&1; then
  compose() { docker-compose -f compose.yaml "$@"; }
else
  compose() { docker compose -f compose.yaml "$@"; }
fi
docker info >/dev/null
compose version
sha256sum -c SHA256SUMS
compose config -q
docker image load -i images.tar
while IFS= read -r ref; do
  platform=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$ref")
  if [ "$platform" != linux/amd64 ]; then
    echo "Invalid image: $ref ($platform)" >&2
    exit 1
  fi
done < images.txt
mkdir -p state
if ! compose up -d --pull never --no-build --wait --wait-timeout 900; then
  compose ps -a
  echo "Inspect Compose logs and keep state/ intact." >&2
  exit 1
fi
compose ps -a
echo "CubePlex is ready on port 3000. See README.txt for owner setup and model settings."
