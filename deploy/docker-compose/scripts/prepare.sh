#!/usr/bin/env bash
# Prepare local credentials once. Never print the setup key or pass it as an argument.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ -f .env ]] || { echo "Copy .env.example to .env first" >&2; exit 1; }
mkdir .prepare-lock || { echo "Another installer is running" >&2; exit 1; }
trap 'rmdir .prepare-lock' EXIT
chmod 600 .env

if ! grep -Eq '^[[:space:]]*BROKER_PASSWORD=' .env; then
  password="$(openssl rand -hex 32)"
  printf '\nBROKER_PASSWORD=%s\n' "$password" >>.env
fi
if ! grep -Eq '^[[:space:]]*SETUP_KEY_SHA256=' .env; then
  if [[ ! -f .setup-key ]]; then
    (set -C; openssl rand -hex 32 >.setup-key)
  fi
  key="$(cat .setup-key)"
  [[ "$key" =~ ^[0-9a-f]{64}$ ]] || { echo "Invalid .setup-key" >&2; exit 1; }
  digest="$(printf %s "$key" | openssl dgst -sha256 -r | cut -d' ' -f1)"
  printf '\nSETUP_KEY_SHA256=%s\n' "$digest" >>.env
  echo "Retrieve the initial owner key from .setup-key and remove it after setup."
fi
