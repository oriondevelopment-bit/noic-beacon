#!/bin/sh
# LAN-only IoT discovery firewall helper for NOIC Beacon.
#
# Inserts iptables INPUT ACCEPT rules for UDP discovery ports used by
# Samsung SSDP (1900), Matter/mDNS (5353), and Tuya/SmartLife local
# broadcast (6666, 6667, 7000) — strictly from RFC-1918 private LAN
# subnets. Never opens TCP. Never enables SSH. Never changes the
# default INPUT policy (DROP stays DROP).
#
# Why this is safe:
#   These UDP ports are how bulbs, TVs, and Matter devices announce
#   themselves on home Wi-Fi. Restricting the source to 10/8, 172.16/12
#   and 192.168/16 means a packet from the public internet cannot match
#   the rule even if the Spot had a WAN address. Replies still need the
#   existing established/related allow. No SSH (22) or companion TCP
#   ports are touched here.
#
# Idempotent: re-running does not duplicate rules. Inserts before the
# first DROP in INPUT so a later catch-all DROP still works.
#
# Kernels without xt_multiport fall back to one rule per port.
#
# Usage:
#   allow-lan-iot-discovery.sh              # apply (default)
#   allow-lan-iot-discovery.sh --dry-run    # print commands only
#   allow-lan-iot-discovery.sh --status     # whether rules are present
#   allow-lan-iot-discovery.sh --flush      # remove only our commented rules
#
# Never flashes hardware. Safe to run on a desktop for review.

set -eu

COMMENT="noic-beacon-lan-iot"
LAN_CIDRS="192.168.0.0/16 10.0.0.0/8 172.16.0.0/12"
UDP_PORTS="1900 5353 6666 6667 7000"
MULTIPORT_PORTS="1900,5353,6666,6667,7000"
MODE=apply
IPTABLES=${GROK_SPOT_IPTABLES:-iptables}

usage() {
  sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'
}

log() { printf '%s\n' "$*"; }

have_iptables() {
  command -v "$IPTABLES" >/dev/null 2>&1 || [ -x "$IPTABLES" ]
}

# True when the iptables binary accepts `-m multiport`. Never loads a
# test rule into the live table.
multiport_available() {
  "$IPTABLES" -m multiport -h >/dev/null 2>&1
}

rule_exists() {
  "$IPTABLES" -C INPUT "$@" >/dev/null 2>&1
}

# Insert ACCEPT before the first DROP in INPUT; append if there is no DROP.
insert_before_drop() {
  drop_line=$("$IPTABLES" -L INPUT --line-numbers -n 2>/dev/null | awk '$1 ~ /^[0-9]+$/ && /DROP/ { print $1; exit }' || true)
  if [ -n "${drop_line:-}" ]; then
    "$IPTABLES" -I INPUT "$drop_line" "$@"
  else
    "$IPTABLES" -A INPUT "$@"
  fi
}

emit_plan() {
  log "# LAN-only IoT discovery plan (iptables INPUT, UDP, RFC1918 only)"
  log "# mode: $MODE"
  log "# never opens TCP, never enables SSH, never changes INPUT policy"
  log "# ports: $UDP_PORTS"
  log "# sources: $LAN_CIDRS"
  log ""
  if [ "$MODE" != "dry-run" ] && have_iptables && multiport_available; then
    log "# xt_multiport available — one rule per LAN subnet"
    for cidr in $LAN_CIDRS; do
      log "$IPTABLES -I INPUT -p udp -s $cidr -m multiport --dports $MULTIPORT_PORTS -m comment --comment $COMMENT -j ACCEPT"
    done
  else
    if [ "$MODE" = "dry-run" ]; then
      log "# preferred (xt_multiport):"
      for cidr in $LAN_CIDRS; do
        log "$IPTABLES -I INPUT -p udp -s $cidr -m multiport --dports $MULTIPORT_PORTS -m comment --comment $COMMENT -j ACCEPT"
      done
      log "# fallback (no xt_multiport) — one UDP port per rule:"
    else
      log "# xt_multiport missing — per-port fallback"
    fi
    for cidr in $LAN_CIDRS; do
      for port in $UDP_PORTS; do
        log "$IPTABLES -I INPUT -p udp -s $cidr --dport $port -m comment --comment $COMMENT -j ACCEPT"
      done
    done
  fi
  log ""
  log "# INPUT policy is not modified. SSH (TCP 22) is not opened."
}

apply_rules() {
  if ! have_iptables; then
    log "iptables is not installed; refusing --apply (plan only)"
    MODE=dry-run
    emit_plan
    return 0
  fi

  use_multiport=0
  if multiport_available; then
    use_multiport=1
  fi

  added=0
  skipped=0
  fallback=0

  if [ "$use_multiport" -eq 1 ]; then
    for cidr in $LAN_CIDRS; do
      set -- -p udp -s "$cidr" -m multiport --dports "$MULTIPORT_PORTS" -m comment --comment "$COMMENT" -j ACCEPT
      if rule_exists "$@"; then
        skipped=$((skipped + 1))
        continue
      fi
      if insert_before_drop "$@"; then
        added=$((added + 1))
      else
        use_multiport=0
        fallback=1
        break
      fi
    done
  fi

  if [ "$use_multiport" -eq 0 ]; then
    fallback=1
    for cidr in $LAN_CIDRS; do
      for port in $UDP_PORTS; do
        set -- -p udp -s "$cidr" --dport "$port" -m comment --comment "$COMMENT" -j ACCEPT
        if rule_exists "$@"; then
          skipped=$((skipped + 1))
          continue
        fi
        insert_before_drop "$@"
        added=$((added + 1))
      done
    done
  fi

  log "ok=true added=$added skipped=$skipped fallback_per_port=$fallback comment=$COMMENT"
  log "udp_ports=$UDP_PORTS lan=$LAN_CIDRS tcp_opened=false ssh_opened=false policy_unchanged=true"
}

flush_rules() {
  if ! have_iptables; then
    log "iptables is not installed; nothing to flush"
    return 0
  fi
  # Delete our commented rules only, from the bottom of INPUT so line
  # numbers stay stable. Never flush the whole chain.
  i=0
  while [ "$i" -lt 64 ]; do
    line=$("$IPTABLES" -L INPUT --line-numbers -n 2>/dev/null | awk -v c="$COMMENT" '
      index($0, c) { print $1 }
    ' | tail -n 1 || true)
    [ -n "${line:-}" ] || break
    "$IPTABLES" -D INPUT "$line"
    i=$((i + 1))
  done
  log "ok=true flushed_comment=$COMMENT"
}

status_check() {
  if ! have_iptables; then
    log "ok=false iptables=missing applied=false"
    log "hint: iptables not installed; Python grok-spot firewall status still reports the policy"
    return 0
  fi
  count=$("$IPTABLES" -L INPUT -n 2>/dev/null | grep -c "$COMMENT" || true)
  log "ok=true iptables=present applied=$count comment=$COMMENT"
  log "udp_ports=$UDP_PORTS lan=$LAN_CIDRS tcp_opened=false ssh_opened=false"
  return 0
}

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --dry-run) MODE=dry-run ;;
    --apply) MODE=apply ;;
    --flush) MODE=flush ;;
    --status) MODE=status ;;
    --print-plan) MODE=dry-run ;;
    *) log "unknown flag: $1"; usage; exit 2 ;;
  esac
  shift
done

case "$MODE" in
  status) status_check ;;
  apply) apply_rules ;;
  flush) flush_rules ;;
  *) emit_plan; log "# dry-run only; re-run with --apply to insert LAN-only UDP rules" ;;
esac
