#!/bin/sh
# Keeps an RK1 node's network card healthy. At startup it turns off Ethernet
# flow control (pause frames) and Energy-Efficient Ethernet so heavy storage
# traffic on the Turing Pi 2 switch cannot pause transmit queues long enough
# to trigger kernel adapter resets. Then it watches the link and brings the
# node back if the card ever gets stuck.
#
# We only treat the node as cut off when we can't reach the router or any of
# the other nodes. That way a router reboot, or one other node going down,
# won't set this off. Once we're sure, we switch the network card off and on
# again, which usually unsticks it. If that doesn't work, we save anything
# waiting to be written to disk and reboot the node.
set -u

: "${IFACE:=end0}"
: "${TARGETS:?space-separated IPs to probe}"
: "${HOST_IP:?node IP, excluded from TARGETS}"
: "${CHECK_INTERVAL:=10}"
: "${FAIL_THRESHOLD:=6}"
: "${BOUNCE_WAIT:=60}"
: "${MIN_UPTIME:=1800}"
: "${DRY_RUN:=false}"

log() {
  echo "nic-watchdog: $*"
  echo "nic-watchdog: $*" > /dev/kmsg 2>/dev/null || true
}

reachable() {
  for target in $TARGETS; do
    [ "$target" = "$HOST_IP" ] && continue
    ping -c 1 -W 2 -I "$IFACE" "$target" > /dev/null 2>&1 && return 0
  done
  return 1
}

act() {
  if [ "$DRY_RUN" = "true" ]; then
    log "DRY_RUN: would run: $*"
  else
    "$@"
  fi
}

reboot_node() {
  uptime=$(cut -d. -f1 /proc/uptime)
  if [ "$uptime" -lt "$MIN_UPTIME" ]; then
    log "still isolated but uptime ${uptime}s < ${MIN_UPTIME}s; not rebooting"
    return
  fi
  log "link bounce did not recover $IFACE; syncing and rebooting"
  act sh -c 'echo s > /proc/sysrq-trigger'
  sleep 5
  act sh -c 'echo b > /proc/sysrq-trigger'
}

configure_nic() {
  # Only change flow control when it is currently on, because turning it off
  # briefly drops the link while the card re-negotiates.
  if ethtool -a "$IFACE" 2>/dev/null | grep -Eq '^(Autonegotiate|RX|TX|RX negotiated|TX negotiated):[[:space:]]+on$'; then
    log "disabling flow control (pause frames) on $IFACE"
    act ethtool -A "$IFACE" autoneg off rx off tx off || log "warning: could not disable flow control on $IFACE"
  fi
  if ethtool --show-eee "$IFACE" 2>/dev/null | grep -Eq 'EEE status:[[:space:]]+enabled'; then
    log "disabling Energy-Efficient Ethernet on $IFACE"
    act ethtool --set-eee "$IFACE" eee off || log "warning: could not disable EEE on $IFACE"
  fi
}

log "watching $IFACE on $HOST_IP (targets: $TARGETS, dry run: $DRY_RUN)"
configure_nic
failures=0
while true; do
  if reachable; then
    [ "$failures" -gt 0 ] && log "$IFACE reachable again after $failures failed checks"
    failures=0
  else
    failures=$((failures + 1))
    if [ "$failures" -ge "$FAIL_THRESHOLD" ]; then
      log "no target reachable over $IFACE for $failures checks; recent kernel log follows"
      dmesg | tail -n 100
      log "bouncing $IFACE"
      act ip link set "$IFACE" down
      sleep 3
      act ip link set "$IFACE" up
      sleep 3
      configure_nic
      sleep "$BOUNCE_WAIT"
      if reachable; then
        log "$IFACE recovered after link bounce"
      else
        reboot_node
      fi
      failures=0
    fi
  fi
  sleep "$CHECK_INTERVAL"
done
