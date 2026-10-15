#!/bin/bash
set -e

# ── WireGuard tunnel ───────────────────────────────────────────────
if [ -n "$WG_PRIVATE_KEY" ] && [ -n "$WG_PEER_PUBLIC_KEY" ] && [ -n "$WG_PEER_ENDPOINT" ]; then
  echo "Configuring WireGuard tunnel..."

  sed \
    -e "s|__WG_PRIVATE_KEY__|${WG_PRIVATE_KEY}|g" \
    -e "s|__WG_ADDRESS__|${WG_ADDRESS:-192.168.0.239/32}|g" \
    -e "s|__WG_PEER_PUBLIC_KEY__|${WG_PEER_PUBLIC_KEY}|g" \
    -e "s|__WG_PEER_ALLOWEDIPS__|${WG_PEER_ALLOWEDIPS:-192.168.0.0/20}|g" \
    -e "s|__WG_PEER_ENDPOINT__|${WG_PEER_ENDPOINT}|g" \
    -e "s|__WG_PEER_PERSISTENT_KEEPALIVE__|${WG_PEER_PERSISTENT_KEEPALIVE:-25}|g" \
    /etc/wireguard/wg0.conf.template > /etc/wireguard/wg0.conf

  # Bring down stale interface if present
  ip link delete wg0 2>/dev/null || true

  # Use wg-quick but ignore route errors (route may already exist)
  wg-quick up wg0 || true
  # Keep the docker bridge subnet on eth0: full-tunnel WireGuard (table
  # 51820) would otherwise route replies to the bridge gateway
  # (docker-proxy's local end for host-mapped ports) via wg0 and drop them.
  BRIDGE_NET=$(ip -4 route show table main | awk '/scope link/ {print $1; exit}')
  [ -n "$BRIDGE_NET" ] && ip route replace ${BRIDGE_NET} dev eth0 table 51820 2>/dev/null || true


  # WireGuard's default route (table 51820, consulted before main) would
  # swallow local traffic. Keep the host gateway (host.docker.internal,
  # e.g. the UPS feed) on the docker bridge instead.
  HOST_GW=$(python3 -c "import socket; print(socket.gethostbyname('host.docker.internal'))" 2>/dev/null || true)
  BRIDGE_GW=$(ip -4 route show | awk '/^default/ {print $3; exit}')
  if [ -n "$HOST_GW" ] && [ -n "$BRIDGE_GW" ]; then
    ip route replace ${HOST_GW}/32 via ${BRIDGE_GW} dev eth0 table 51820 2>/dev/null || true
  fi

  echo "WireGuard tunnel established"
  wg show
else
  echo "WireGuard: skipping (missing env vars)"
fi

exec "$@"
