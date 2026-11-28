#!/usr/bin/env bash
# 73-fleet-crawl: the fleet crawl relay — first "fleet common service" (boss-hosted, shared by every node).
#
# WHY: web_search / web_extract need a crawl vendor key. Instead of one key per node or per company, the boss runs
# one relay that holds the fleet key; nodes set FLEETCRAWL_API_URL (hermes-config .env.template) and hold no key.
# The vendor is named only here (fleet-crawl/fleet-crawl.conf + the 1Password ref), so swapping vendors never
# touches nodes. Wiki: components/fleet-crawl.md.
#
# Installs (boss only, Linux/systemd): /opt/fleet-crawl/fleet_crawl_relay.py, /etc/fleet-crawl/{fleet-crawl.conf,
# secrets.env (root 0600, from 1Password)}, fleet-crawl.service (sandboxed, DynamicUser), logrotate, and the
# tailnet-only publish `tailscale serve --https=3990 -> 127.0.0.1:3991`. Retires the /srv/fleet-crawl prototype.
# Skip key: fleet-crawl.

set -euo pipefail
# shellcheck disable=SC1091
source "$(dirname "$0")/common.sh"
REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
CONTROL_PLANE_IP="100.122.202.37"
PUBLIC_PORT=3990
LOCAL_ADDR="127.0.0.1:3991"
KEY_REF="op://hermes/Firecrawl - Service and key/API key"

step "fleet-crawl (shared crawl/search relay, boss only)"

if ! tier_allows R; then
  skip "fleet-crawl skipped (tier below R)"
  return 0 2>/dev/null || exit 0
fi
if is_skipped fleet-crawl; then
  skip "fleet-crawl skipped (HERMES_SKIP includes fleet-crawl)"
  return 0 2>/dev/null || exit 0
fi
if ! role_includes server; then
  skip "role=$ROLE — fleet-crawl runs on the boss only"
  return 0 2>/dev/null || exit 0
fi
if [[ "$OS" == "macos" ]] || ! have systemctl; then
  skip "fleet-crawl: not a systemd host"
  return 0 2>/dev/null || exit 0
fi
if ! ip -4 addr show 2>/dev/null | grep -q "inet ${CONTROL_PLANE_IP}/"; then
  skip "fleet-crawl: this host does not own ${CONTROL_PLANE_IP} (not the boss)"
  return 0 2>/dev/null || exit 0
fi

SRC="$REPO_ROOT/fleet-crawl"
ETC=/etc/fleet-crawl
changed=0
inst() {  # inst <mode> <src> <dst>: install only when content differs; sets changed=1
  if ! sudo cmp -s "$2" "$3" 2>/dev/null; then
    sudo install -D -m "$1" "$2" "$3"; changed=1; info "installed $3"
  fi
}
sudo install -d -m 0755 /opt/fleet-crawl
sudo install -d -m 0750 "$ETC"
inst 0644 "$SRC/fleet_crawl_relay.py" /opt/fleet-crawl/fleet_crawl_relay.py
inst 0644 "$SRC/fleet-crawl.conf" "$ETC/fleet-crawl.conf"
inst 0644 "$SRC/systemd/fleet-crawl.service" /etc/systemd/system/fleet-crawl.service
inst 0644 "$SRC/logrotate.conf" /etc/logrotate.d/fleet-crawl

# Upstream key from 1Password → secrets.env (kept as-is when op is unavailable; value never printed or in argv).
render_secrets() {
  if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" && -f "$HOME/.hermes-bootstrap.conf" ]]; then
    # shellcheck disable=SC1091
    . "$HOME/.hermes-bootstrap.conf" || true
  fi
  have op || { warn "op not installed — keeping existing $ETC/secrets.env"; return 0; }
  local k tmp
  if ! k="$(op read "$KEY_REF" 2>/dev/null)" || [[ -z "$k" ]]; then
    warn "could not read the fleet crawl key from 1Password — keeping existing $ETC/secrets.env"
    return 0
  fi
  tmp="$(umask 077; mktemp)"
  printf 'FLEETCRAWL_UPSTREAM_KEY=%s\n' "$k" >"$tmp"
  unset k
  if ! sudo cmp -s "$tmp" "$ETC/secrets.env" 2>/dev/null; then
    sudo install -m 0600 -o root -g root "$tmp" "$ETC/secrets.env"; changed=1; info "secrets.env refreshed from 1Password"
  fi
  rm -f "$tmp"
}
render_secrets
if sudo test -e "$ETC/secrets.env"; then
  sudo chown root:root "$ETC/secrets.env"; sudo chmod 0600 "$ETC/secrets.env"
else
  warn "no $ETC/secrets.env — fleet-crawl cannot start until the key is readable from 1Password"
fi

# Retire the 2026-11-28 prototype (same unit name, files under /srv/fleet-crawl): keep it as a dated copy.
if [[ -d /srv/fleet-crawl ]]; then
  sudo mv /srv/fleet-crawl "/srv/fleet-crawl.prototype-retired-$(date +%Y%m%d)"; changed=1
  info "prototype /srv/fleet-crawl retired (kept as /srv/fleet-crawl.prototype-retired-*)"
fi

sudo systemctl daemon-reload
sudo systemctl enable fleet-crawl.service >/dev/null 2>&1 || true
if [[ "$changed" == 1 ]] || ! systemctl is-active --quiet fleet-crawl.service; then
  sudo systemctl restart fleet-crawl.service
fi

# Tailnet-only publish (idempotent): https://<boss>:3990 -> 127.0.0.1:3991.
if have tailscale; then
  if ! sudo tailscale serve status 2>/dev/null | grep -A1 -E ":${PUBLIC_PORT}( |$)" | grep -q "http://${LOCAL_ADDR}"; then
    sudo tailscale serve --bg --https="${PUBLIC_PORT}" "http://${LOCAL_ADDR}" >/dev/null
    info "tailscale serve :${PUBLIC_PORT} -> ${LOCAL_ADDR} (tailnet only)"
  fi
else
  warn "tailscale not installed — fleet-crawl is not reachable from other nodes"
fi

sleep 2
if curl -s -m5 "http://${LOCAL_ADDR}/healthz" | grep -q '"ok": *true'; then
  ok "fleet-crawl active — https://$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || echo '<boss>'):${PUBLIC_PORT}"
else
  warn "fleet-crawl not answering — check: systemctl status fleet-crawl"
fi
