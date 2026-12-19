#!/usr/bin/env bash
set -euo pipefail

# The pinned Tailscale action directs all Mac DNS to MagicDNS. Each worker
# still needs GitHub DNS for fresh OIDC identities up to the final receipt.
[[ ${RUNNER_OS:-} == macOS && ${RUNNER_ENVIRONMENT:-} == github-hosted ]] || exit 1
resolver=/etc/resolver/appflowy-builder
case "$1" in
  split)
    [[ $BUILDER_BUNDLE_ORIGIN =~ ^https://[a-z0-9-]+\.([a-z0-9-]+\.ts\.net)$ ]] || exit 1
    domain=${BASH_REMATCH[1]}
    sudo mkdir -p /etc/resolver
    printf 'domain %s\nnameserver 100.100.100.100\n' "$domain" | sudo tee "$resolver" >/dev/null
    networksetup -setdnsservers Ethernet Empty
    networksetup -setsearchdomains Ethernet Empty
    ;;
  cleanup)
    # Restore DHCP even if setting up the split resolver failed part way through.
    status=0
    sudo rm -f "$resolver" || status=$?
    networksetup -setdnsservers Ethernet Empty || status=$?
    networksetup -setsearchdomains Ethernet Empty || status=$?
    exit "$status"
    ;;
  *) exit 1 ;;
esac
