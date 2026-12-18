#!/usr/bin/env bash
# =============================================================================
# BNK Forge — One-Command Installer
# =============================================================================
#
# Usage:
#   ./install.sh                  # Linux server (host networking)
#   ./install.sh --local          # macOS / Windows laptop (bridge networking)
#   ./install.sh --help           # Show help
#
# Prerequisites:
#   - Docker Engine 24+ with Compose v2.24+
#   - Network access to ghcr.io (images are public — no registry login required)
#
set -euo pipefail

# ── Defaults ─────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="server"
COMPOSE_CMD="docker compose"

# ── Parse arguments ──────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    --local|-l)
      MODE="local"
      shift
      ;;
    --help|-h)
      echo "BNK Forge Installer"
      echo ""
      echo "Usage:"
      echo "  ./install.sh            Install on Linux server (host networking)"
      echo "  ./install.sh --local    Install on macOS/Windows laptop (bridge networking)"
      echo ""
      echo "Before running, copy .env.example to .env and set your registry + passwords:"
      echo "  cp .env.example .env"
      echo "  \$EDITOR .env"
      exit 0
      ;;
    *)
      echo "Unknown option: $1"
      echo "Run: ./install.sh --help"
      exit 1
      ;;
  esac
done

cd "$SCRIPT_DIR"

# ── bonnyr-f5 #193 M12: strong per-install DB/redis credentials ───────────────
# dist/ runs postgres and redis under host networking, so a published default
# password (`bnkforge_dev_password` / `bnkforge_redis_dev`) is a live, known
# credential on the host loopback. The Helm chart and the IBM installer both
# GENERATE these; dist/ must not be the one path that ships them. Generate strong
# values into the fresh .env at creation time (below), before the DB volume
# initializes, and warn if a pre-existing .env still carries a default.
_gen_secret() {  # $1 = length in chars (default 32); hex only, so it is sed-safe
  local n="${1:-32}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$(( (n + 1) / 2 ))" | cut -c1-"$n"
  else
    LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c "$n"
  fi
}
_env_get() {  # $1 = var name; prints the raw value of the last matching line
  grep -E "^[[:space:]]*$1=" .env 2>/dev/null | tail -n1 | cut -d= -f2- || true
}
_env_set() {  # $1 = var, $2 = value (must be sed-safe: hex/alnum). In-place, portable.
  local var="$1" val="$2"
  if grep -qE "^[[:space:]]*$var=" .env 2>/dev/null; then
    sed -i.bak "s|^[[:space:]]*$var=.*|$var=$val|" .env && rm -f .env.bak
  else
    printf '%s=%s\n' "$var" "$val" >> .env
  fi
}
_ensure_strong_db_cred() {  # $1 = var, $2 = known shipped default. Returns 0 if it generated.
  local cur; cur="$(_env_get "$1")"
  if [ -z "$cur" ] || [ "$cur" = "$2" ]; then
    _env_set "$1" "$(_gen_secret 32)"
    return 0
  fi
  return 1
}

# ── Preflight checks ────────────────────────────────────────────────────────
echo ""
echo "========================================="
echo "  BNK Forge — Installation"
echo "========================================="
echo ""
echo "  Mode:    $MODE"
echo "  Version: $(cat VERSION 2>/dev/null || echo 'unknown')"
echo ""

# Check Docker
if ! command -v docker &>/dev/null; then
  echo "ERROR: Docker is not installed. Install Docker Engine 24+ first."
  exit 1
fi

# Check Docker Compose v2
if ! docker compose version &>/dev/null; then
  echo "ERROR: Docker Compose v2 is not available."
  echo "  Install: https://docs.docker.com/compose/install/"
  exit 1
fi

COMPOSE_VERSION=$(docker compose version --short 2>/dev/null || echo "0.0.0")
echo "  Docker Compose: $COMPOSE_VERSION"

# Check .env
if [ ! -f .env ]; then
  echo ""
  echo "  No .env file found. Creating from .env.example..."
  if [ -f .env.example ]; then
    cp .env.example .env
    echo "  ✓ Created .env from .env.example"
    # bonnyr-f5 #193 M12: replace the published default DB/redis passwords with
    # strong per-install secrets NOW, while the .env is fresh and the postgres/redis
    # data volumes do not yet exist (rotating them after first boot would lock the
    # backend out of an already-initialized DB). Mirrors the Helm chart + IBM installer.
    _ensure_strong_db_cred POSTGRES_PASSWORD bnkforge_dev_password || true
    _ensure_strong_db_cred REDIS_PASSWORD bnkforge_redis_dev || true
    echo "  ✓ Generated strong POSTGRES_PASSWORD and REDIS_PASSWORD (host-networked)"
    echo "  ⚠  Review .env before continuing. In particular:"
    echo "       - BNK_FORGE_REGISTRY (where to pull images)"
    echo "       - MCP_SERVICE_PASSWORD (bonnyr-f5 #193: ships EMPTY; the MCP/AI"
    echo "         assistant integration stays unavailable until you set it)"
    echo ""
    echo "  Edit: nano .env"
    echo "  Then re-run: ./install.sh $([ "$MODE" = "local" ] && echo "--local")"
    exit 1
  else
    echo "  ERROR: No .env.example found. Cannot continue."
    exit 1
  fi
fi

# bonnyr-f5 #193 M12: a PRE-EXISTING .env may still carry the published default DB/
# redis credentials (an older bundle shipped them, or the operator restored them). We
# do NOT silently rotate here: postgres bakes its password into the data volume on
# first init, so a rotate would lock the backend out of an already-initialized DB.
# Warn instead — a known password on a host-networked datastore is a real exposure.
_pg_now="$(_env_get POSTGRES_PASSWORD)"
_rd_now="$(_env_get REDIS_PASSWORD)"
if [ -z "$_pg_now" ] || [ "$_pg_now" = "bnkforge_dev_password" ] \
   || [ -z "$_rd_now" ] || [ "$_rd_now" = "bnkforge_redis_dev" ]; then
  echo ""
  echo "  ⚠  SECURITY: .env still uses a published default database/redis password"
  echo "     (bnkforge_dev_password / bnkforge_redis_dev). postgres and redis run under"
  echo "     host networking, so these are known credentials reachable on the host."
  echo "     For a FRESH install: set strong POSTGRES_PASSWORD and REDIS_PASSWORD in .env"
  echo "     (e.g. openssl rand -hex 24) BEFORE first boot, then re-run — the DB has not"
  echo "     initialized yet. For an EXISTING install: the current password is baked into"
  echo "     the postgres data volume; rotate it deliberately (ALTER USER + update .env)"
  echo "     rather than by editing .env alone."
  echo ""
fi

# Create secrets directory if missing
mkdir -p secrets

# ── Set compose command based on mode ────────────────────────────────────────
if [ "$MODE" = "local" ]; then
  COMPOSE_CMD="docker compose -f docker-compose.yml -f docker-compose.local.yml"
  echo "  Networking: bridge (Docker Desktop)"
else
  COMPOSE_CMD="docker compose"
  echo "  Networking: host (Linux server)"
fi

# Resolve host access URL early so FORGE_EXTERNAL_URL can be populated before backend boot
HTTPS_PORT="${HTTPS_PORT:-8443}"
if [ "$MODE" = "local" ]; then
  URL="https://localhost"
else
  HOST_IP=$(ip route get 1 2>/dev/null | awk '{print $7; exit}' \
    || hostname -I 2>/dev/null | awk '{print $1}' \
    || echo "localhost")
  if [ -z "$HOST_IP" ] || [ "$HOST_IP" = "127.0.0.1" ]; then HOST_IP="localhost"; fi
  URL="https://$HOST_IP:$HTTPS_PORT"
  if [ -z "$(_env_get FORGE_EXTERNAL_URL)" ] && [ "$HOST_IP" != "localhost" ]; then
    _env_set FORGE_EXTERNAL_URL "$URL"
  fi
fi

# ── Pull images ──────────────────────────────────────────────────────────────
echo ""
echo "=== Pulling images from registry ==="
$COMPOSE_CMD pull
echo "  ✓ All images pulled"

# ── Fix volume permissions ───────────────────────────────────────────────────
echo ""
echo "=== Configuring volume permissions ==="
# Project name must match what docker compose uses (volumes are <project>_<name>).
# Compose reads COMPOSE_PROJECT_NAME from .env; otherwise it normalizes the
# directory name (lowercase, invalid chars like '.' stripped).
PROJECT=$(grep -E '^COMPOSE_PROJECT_NAME=' .env 2>/dev/null | head -1 | cut -d= -f2)
if [ -z "$PROJECT" ]; then
  PROJECT=$(basename "$SCRIPT_DIR" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g')
fi
docker run --rm \
  -v "${PROJECT}_bnk-forge-data:/app/projects" \
  -v "${PROJECT}_bnk-forge-keys:/app/keys" \
  -v "${PROJECT}_bnk-forge-agent-token:/app/agent-token" \
  -v "${PROJECT}_state_data:/app/state" \
  -v "${PROJECT}_helm_cache:/home/bnkforge/.cache/helm" \
  -v "${PROJECT}_helm_config:/home/bnkforge/.config/helm" \
  -v "${PROJECT}_helm_charts:/app/helm_charts" \
  -v "${PROJECT}_workspace_data:/app/workspaces" \
  alpine:3.21 sh -c " \
    mkdir -p /app/projects /app/keys /app/agent-token /app/state /app/helm_charts /app/workspaces \
      /home/bnkforge/.cache/helm /home/bnkforge/.config/helm && \
    chown -R 1000:1000 /app/projects /app/keys /app/agent-token /app/state /app/helm_charts \
      /app/workspaces /home/bnkforge" \
  2>/dev/null && echo "  ✓ Volume permissions configured" \
  || echo "  ⚠  Could not pre-configure permissions (may work anyway)"

# ── Artifact runner network ─────────────────────────────────────────────────
# The container-image engine attaches artifact steps to this dedicated bridge
# network (keeps them off the default bridge while preserving the egress they
# need to reach cloud control planes). It must be created explicitly: no service
# joins it — under host networking a service cannot also join a bridge network —
# and compose does not create a network that no service references.
#
# Docker's auto-assigned pool (172.17.0.0/16+, typically landing on
# 172.18.0.0/16) can collide with a host's VPN/management routes, cutting off
# connectivity mid-deploy. No single hardcoded subnet is safe everywhere (a
# fixed 10.200.0.0/24 default also collided on a field site — see issue #422),
# so the subnet is resolved as:
#   1. ARTIFACT_NETWORK_SUBNET set (env or .env) -> "auto" defers to Docker's
#      default-address-pools; any other value is used verbatim.
#   2. Unset -> try each ARTIFACT_NETWORK_SUBNET_CANDIDATES entry in order,
#      picking the first that doesn't overlap the host's routing table.
#   3. No candidate clean -> create with no --subnet and print a warning.
# This is a compact copy of scripts/artifact_network.sh's resolution logic for
# this standalone bundle (it skips the docker-network cross-check to stay
# short, but always checks host routes).
#
# If the network already EXISTS, resolution is skipped entirely: once
# created, its own subnet becomes both a host route and (in the full script)
# an existing docker network subnet, so re-detecting would count it as a
# collision with itself and walk away every time — a mismatch warning that
# never converges (review r2 on issue #422). Re-running install.sh only warns
# when ARTIFACT_NETWORK_SUBNET is an explicit literal CIDR that doesn't match
# what's actually there; auto-detected values never warn.
ARTIFACT_NETWORK="${ARTIFACT_NETWORK:-bnk-forge-artifacts}"
SOCKET_PROXY_NETWORK="${SOCKET_PROXY_NETWORK:-bnk-forge-socket-proxy}"
if [ -z "${ARTIFACT_NETWORK_SUBNET+x}" ] && [ -f .env ]; then
  _an_v="$(grep -E '^[[:space:]]*ARTIFACT_NETWORK_SUBNET=' .env 2>/dev/null | tail -n1 | cut -d= -f2- || true)"
  [ -n "$_an_v" ] && ARTIFACT_NETWORK_SUBNET="$_an_v"
fi
if [ -z "${SOCKET_PROXY_NETWORK_SUBNET+x}" ] && [ -f .env ]; then
  _an_v="$(grep -E '^[[:space:]]*SOCKET_PROXY_NETWORK_SUBNET=' .env 2>/dev/null | tail -n1 | cut -d= -f2- || true)"
  [ -n "$_an_v" ] && SOCKET_PROXY_NETWORK_SUBNET="$_an_v"
fi
if [ -z "${ARTIFACT_NETWORK_SUBNET_CANDIDATES+x}" ] && [ -f .env ]; then
  _an_v="$(grep -E '^[[:space:]]*ARTIFACT_NETWORK_SUBNET_CANDIDATES=' .env 2>/dev/null | tail -n1 | cut -d= -f2- || true)"
  [ -n "$_an_v" ] && ARTIFACT_NETWORK_SUBNET_CANDIDATES="$_an_v"
fi
unset _an_v
ARTIFACT_NETWORK_SUBNET="${ARTIFACT_NETWORK_SUBNET:-}"
SOCKET_PROXY_NETWORK_SUBNET="${SOCKET_PROXY_NETWORK_SUBNET:-}"
ARTIFACT_NETWORK_SUBNET_CANDIDATES="${ARTIFACT_NETWORK_SUBNET_CANDIDATES:-10.200.0.0/24 10.200.1.0/24 192.168.200.0/24 192.168.201.0/24 10.213.37.0/24 172.31.255.0/24}"

_an_overlap() {
  awk -v c1="$1" -v c2="$2" '
    function pow2(n,    r, i) { r = 1; for (i = 0; i < n; i++) r = r * 2; return r }
    function ip2int(ip,    p, n) { n = split(ip, p, "."); if (n != 4) return -1; return p[1]*16777216 + p[2]*65536 + p[3]*256 + p[4] }
    function nstart(ip, pfx,    b) { b = pow2(32 - pfx); return int(ip / b) * b }
    function nend(ip, pfx,    b) { b = pow2(32 - pfx); return nstart(ip, pfx) + b - 1 }
    BEGIN {
      n1 = split(c1, a1, "/"); ip1 = ip2int(a1[1]); p1 = (n1 == 2 ? a1[2] : 32)
      n2 = split(c2, a2, "/"); ip2 = ip2int(a2[1]); p2 = (n2 == 2 ? a2[2] : 32)
      if (ip1 < 0 || ip2 < 0) exit 1
      s1 = nstart(ip1, p1); e1 = nend(ip1, p1); s2 = nstart(ip2, p2); e2 = nend(ip2, p2)
      exit (s1 <= e2 && s2 <= e1) ? 0 : 1
    }'
}

_an_routes() {
  if command -v ip >/dev/null 2>&1; then
    ip route show 2>/dev/null | awk '$1 != "default" && $1 ~ /\// { print $1 }' || true
  elif command -v netstat >/dev/null 2>&1; then
    netstat -rn -f inet 2>/dev/null | awk '
      $1 == "Destination" || $1 == "default" { next }
      $1 ~ /^(link#|lo0|127($|\.)|169\.254)/ { next }
      $1 ~ /^[0-9]+(\.[0-9]+){0,3}(\/[0-9]+)?$/ {
        d = $1
        if (d ~ /\//) { print d; next }
        n = split(d, o, ".")
        for (i = n + 1; i <= 4; i++) o[i] = 0
        printf "%s.%s.%s.%s/%d\n", o[1], o[2], o[3], o[4], n * 8
      }' || true
  fi
  return 0
}

_an_docker_subnets() {
  _ids="$(docker network ls -q 2>/dev/null || true)"
  [ -n "$_ids" ] || return 0
  for _nid in $_ids; do
    docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' "$_nid" 2>/dev/null || true
  done
}

_an_resolve() {
  _explicit="$1"; _extra="$2"
  if [ -n "$_explicit" ]; then
    echo "$_explicit"
    return 0
  fi
  _an_busy="$(_an_routes) $(_an_docker_subnets) $_extra"
  for _an_cand in $ARTIFACT_NETWORK_SUBNET_CANDIDATES; do
    _an_clean=true
    for _an_r in $_an_busy; do
      if _an_overlap "$_an_cand" "$_an_r"; then _an_clean=false; break; fi
    done
    if [ "$_an_clean" = true ]; then
      echo "$_an_cand"
      return 0
    fi
  done
  echo "auto"
}

_AN_EXTRA_COLLISIONS=""
_an_ensure_network() {
  _net="$1"; _explicit="$2"; _label="$3"
  if docker network inspect "$_net" >/dev/null 2>&1; then
    existing_subnet=$(docker network inspect -f '{{(index .IPAM.Config 0).Subnet}}' "$_net" 2>/dev/null || true)
    if [ -n "$_explicit" ] && [ "$_explicit" != "auto" ] && [ -n "$existing_subnet" ] && [ "$existing_subnet" != "$_explicit" ]; then
      echo ""
      echo "=========================================================="
      echo "  WARNING: $_net subnet does not match config"
      echo "  Existing subnet:   $existing_subnet"
      echo "  Configured subnet: $_explicit"
      echo "  This network was not recreated (containers may be attached)."
      echo "  To apply the configured subnet: stop the stack, run"
      echo "    docker network rm $_net"
      echo "  then re-run this script."
      echo "=========================================================="
    fi
    [ -n "$existing_subnet" ] && _AN_EXTRA_COLLISIONS="${_AN_EXTRA_COLLISIONS:+$_AN_EXTRA_COLLISIONS }$existing_subnet"
    return 0
  fi

  _resolved="$(_an_resolve "$_explicit" "$_AN_EXTRA_COLLISIONS")"
  echo ""
  echo "=== Creating $_label network ($_net) ==="
  if [ "$_resolved" = "auto" ]; then
    if [ "$_explicit" = "auto" ]; then
      echo "  subnet=auto: deferring to Docker's default-address-pools."
    else
      echo "=========================================================="
      echo "  WARNING: no candidate subnet is free of host-route collisions:"
      echo "    $ARTIFACT_NETWORK_SUBNET_CANDIDATES"
      echo "  Creating $_net without --subnet (Docker will pick from its"
      echo "  default pool, which may still collide)."
      echo "  Recommended: set ARTIFACT_NETWORK_SUBNET / SOCKET_PROXY_NETWORK_SUBNET,"
      echo "  or dedicate a Docker default-address-pool via /etc/docker/daemon.json:"
      echo '    { "default-address-pools": [ { "base": "192.168.200.0/20", "size": 24 } ] }'
      echo "  then restart docker."
      echo "=========================================================="
    fi
    docker network create --driver bridge "$_net" >/dev/null
  else
    docker network create --driver bridge --subnet "$_resolved" "$_net" >/dev/null
    _AN_EXTRA_COLLISIONS="${_AN_EXTRA_COLLISIONS:+$_AN_EXTRA_COLLISIONS }$_resolved"
  fi
}

_an_ensure_network "$ARTIFACT_NETWORK" "$ARTIFACT_NETWORK_SUBNET" "artifact runner"
_an_ensure_network "$SOCKET_PROXY_NETWORK" "$SOCKET_PROXY_NETWORK_SUBNET" "socket proxy"

# ── Start infrastructure ────────────────────────────────────────────────────
echo ""
echo "=== Starting infrastructure (postgres, redis) ==="
$COMPOSE_CMD up -d postgres redis
echo "  Waiting for database..."
for i in $(seq 1 20); do
  if docker exec bnk-forge-postgres pg_isready -U bnkforge > /dev/null 2>&1; then
    echo "  ✓ Database ready"
    break
  fi
  if [ "$i" = "20" ]; then
    echo "  ERROR: Database did not become ready within 20s"
    echo "  Check: docker logs bnk-forge-postgres"
    exit 1
  fi
  sleep 1
done

# ── Start all services ──────────────────────────────────────────────────────
echo ""
echo "=== Starting all services ==="
$COMPOSE_CMD up -d
for _stale_net in "${PROJECT}_default" "bnk-forge_default"; do
  docker network rm "$_stale_net" >/dev/null 2>&1 || true
done

# ── Wait for health ─────────────────────────────────────────────────────────
echo ""
echo "=== Waiting for backend health ==="
for i in $(seq 1 12); do
  if curl -sf http://localhost:8000/api/health > /dev/null 2>&1; then
    echo "  ✓ Backend healthy"
    break
  fi
  if [ "$i" = "12" ]; then
    echo "  ⚠  Backend did not become healthy within 60s"
    echo "  Check: docker logs bnk-forge-backend"
  fi
  echo "  Waiting... ($i/12)"
  sleep 5
done

# ── Verify the Docker socket proxy (container-image / artifact engine) ───────
# The artifact deploy engine runs each step as a sibling container through this
# scoped proxy. Without it, a blueprint deploy fails at the first step.
echo ""
echo "=== Verifying container-engine socket proxy ==="
if docker ps --filter name=bnk-forge-docker-socket-proxy --filter status=running -q | grep -q .; then
  echo "  ✓ docker-socket-proxy is running"
  # In server (host-net) mode the proxy publishes to the host loopback, so the
  # Docker API is reachable here at 127.0.0.1:2375 (a scoped, read-only view).
  if [ "$MODE" = "server" ]; then
    if curl -sf http://127.0.0.1:2375/version > /dev/null 2>&1; then
      echo "  ✓ Scoped Docker API reachable at tcp://127.0.0.1:2375"
    else
      echo "  ⚠  Proxy is up but tcp://127.0.0.1:2375/version did not respond yet."
    fi
  fi
else
  echo "  ⚠  docker-socket-proxy is NOT running — the container-image (artifact)"
  echo "     deploy engine will fail at its first step."
  echo "     Check: docker logs bnk-forge-docker-socket-proxy"
fi

# ── Show status ─────────────────────────────────────────────────────────────
echo ""
$COMPOSE_CMD ps
echo ""

# bonnyr-f5 #193 M3: the shipped .env leaves MCP_SERVICE_PASSWORD empty, so a default
# install brings the mcp service up but its auth probe can never pass (the backend
# leaves the 'mcp' account unseeded). An UPGRADING operator's legacy .env is worse: it
# carries `MCP_PASSWORD=changeme`, which the backend REFUSES as a known-default, so
# MCP is just as dead — but the value is non-empty, so the old check missed it and
# printed "complete!" with no warning (fail-open). Surface all three cases here.
_mcp_strip_quotes() {  # normalize $1: trim surrounding whitespace + one quote layer
  local v="$1"
  # bonnyr-f5 #193 M8: TRIM whitespace as well as quotes, before AND after the quote
  # strip. Without this, `MCP_SERVICE_PASSWORD=changeme ` (a stray trailing space, or a
  # leading one, or `" changeme "`) slipped past the known-default `case` below, so the
  # guard printed "complete!" (fail-open) on a value the backend still treats as the
  # `changeme` default and refuses — MCP silently dead. Trim outer space, strip one
  # matched quote layer, trim again (covers `" changeme "`).
  v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"   # trim outer whitespace
  case "$v" in
    \"*\") v="${v#\"}"; v="${v%\"}" ;;   # "..."  -> compose strips these, so must we
    \'*\') v="${v#\'}"; v="${v%\'}" ;;   # '...'
  esac
  v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"   # trim inside-quote whitespace
  printf '%s' "$v"
}
MCP_PW=$(_mcp_strip_quotes "$(grep -E '^[[:space:]]*MCP_SERVICE_PASSWORD=' .env 2>/dev/null | tail -n1 | cut -d= -f2- || true)")
# Fall back to the legacy alias the compose files still honor (MCP_PASSWORD).
if [ -z "$MCP_PW" ]; then
  MCP_PW=$(_mcp_strip_quotes "$(grep -E '^[[:space:]]*MCP_PASSWORD=' .env 2>/dev/null | tail -n1 | cut -d= -f2- || true)")
fi
# Treat a known-default (what the backend's MCP_KNOWN_DEFAULT_PASSWORDS rejects) as
# unusable — MCP will not come up on it, so it is functionally unset here.
MCP_USABLE=1
if [ -z "$MCP_PW" ]; then
  MCP_USABLE=0
else
  case "$MCP_PW" in
    changeme|mcp-service-changeme) MCP_USABLE=0 ;;
  esac
fi

echo "========================================="
echo "  ✅ Installation complete!"
echo ""
echo "  Version: $(cat VERSION 2>/dev/null || echo 'unknown')"
echo ""
if [ "$MCP_USABLE" = "0" ]; then
  echo "  ⚠  MCP (AI assistant) integration is NOT active: MCP_SERVICE_PASSWORD is"
  echo "     unset or set to a known default (e.g. 'changeme', which the backend"
  echo "     refuses) in .env, so the bundled MCP server cannot authenticate — every"
  echo "     tool call 401s. The rest of the stack is unaffected."
  # bonnyr-f5 #193 (deploy minor): describe what the PINNED image's healthcheck
  # actually reports, not an aspirational signal. The mcp auth-probe
  # (bnk_forge_mcp.healthcheck) SKIPS the probe and returns healthy when NO
  # credential is set (has_credentials == False), so an unset password shows a
  # GREEN/healthy mcp container even though it cannot serve; a known-default value
  # is non-empty, so the probe runs and the container goes UNHEALTHY on the 401.
  echo "     Note: with MCP_SERVICE_PASSWORD unset the mcp container may still report"
  echo "     healthy (the probe is skipped when no credential is set); a known-default"
  echo "     value instead drives it UNHEALTHY. Either way MCP will not serve — confirm"
  echo "     with a real tool call rather than the container's health status."
  echo "     To enable it: set MCP_SERVICE_PASSWORD in .env to a strong, non-default"
  echo "     value and run"
  echo "       $COMPOSE_CMD up -d"
  echo ""
fi
echo "  Open: $URL"
if [ "$URL" != "https://localhost" ]; then
  echo "        (accept the self-signed certificate warning)"
fi
echo ""
# bonnyr-f5 #193 B1: with DEFAULT_ADMIN_PASSWORD unset the value is OMITTED from the
# container (passthrough), so the pinned image applies its OWN default: an image that
# generates writes it to /app/keys/initial_admin_password; an older pinned image seeds
# its documented built-in default (e.g. "changeme") and that file does not exist.
echo "  Login: admin  (password: the DEFAULT_ADMIN_PASSWORD you set in .env, if any."
echo "         Otherwise, on an image that generates one:"
echo "           docker compose exec backend cat /app/keys/initial_admin_password"
echo "         If that file does not exist, this image seeds its built-in default"
echo "         (e.g. 'changeme') — log in and change it immediately.)"
echo ""
echo "  Next steps:"
echo "    1. Change your password on first login"
echo "    2. Browse deployable blueprints in Build → Catalog"
echo "    3. Create your first project in Build → Projects"
echo "========================================="
