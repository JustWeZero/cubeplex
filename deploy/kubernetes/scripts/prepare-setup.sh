#!/usr/bin/env bash
set -euo pipefail

NAMESPACE="${NAMESPACE:-cubeplex}"
RELEASE="${RELEASE:-cubeplex}"
KUBE_CONTEXT="${KUBE_CONTEXT:-}"

KUBECTL_CTX_ARGS=()
if [[ -n "$KUBE_CONTEXT" ]]; then
  KUBECTL_CTX_ARGS=(--context "$KUBE_CONTEXT")
fi

# Keep plaintext out of values, release history, command arguments and logs.
kubectl_ctx() { kubectl "${KUBECTL_CTX_ARGS[@]}" "$@"; }
if [[ -z "$(kubectl_ctx get namespace "$NAMESPACE" --ignore-not-found -o name)" ]]; then
  kubectl_ctx create namespace "$NAMESPACE"
fi
setup_secret="$RELEASE-setup"
existing="$(kubectl_ctx -n "$NAMESPACE" get secret "$setup_secret" --ignore-not-found -o name)"
if [[ -z "$existing" ]]; then
  (
    umask 077
    temp="$(mktemp -d)"
    trap 'rm -f "$temp/key" "$temp/sha256"; rmdir "$temp"' EXIT
    openssl rand -hex 32 | tr -d '\n' >"$temp/key"
    openssl dgst -sha256 -r <"$temp/key" | cut -d' ' -f1 | tr -d '\n' >"$temp/sha256"
    kubectl_ctx -n "$NAMESPACE" create secret generic "$setup_secret" \
      --from-file=key="$temp/key" --from-file=sha256="$temp/sha256"
    echo "Retrieve the initial owner key from Secret $setup_secret (key) in $NAMESPACE."
  )
fi
