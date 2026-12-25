#!/usr/bin/env bash
# Deploy / update the InRealm2 Cloud API behind Caddy for https://viewer.inrealm.cc
#
#   cd /opt/inrealm/inrealm2-cloud/deploy/viewer.inrealm.cc
#   cp .env.production.example .env && chmod 600 .env   # then fill in real values
#   ./deploy.sh
#
# Optional overrides:
#   CADDY_MAIN_CONFIG=/etc/caddy/Caddyfile   main Caddy config that imports ./Caddyfile
#   HEALTH_URL=http://127.0.0.1:8000/api/health
#   HEALTH_TIMEOUT=120                       seconds to wait for the API
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$DIR/.env"
COMPOSE_FILE="$DIR/docker-compose.production.yml"
CADDYFILE="$DIR/Caddyfile"
CADDY_MAIN_CONFIG="${CADDY_MAIN_CONFIG:-/etc/caddy/Caddyfile}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/api/health}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-120}"

die() { echo "ERROR: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "'$1' is required but not installed"; }

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then SUDO="sudo"; fi

# Reads the last VAR=value line from .env without sourcing it (values may contain & ? $ etc.).
get_var() { grep -E "^$1=" "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true; }

need docker
need curl
need caddy
docker compose version >/dev/null 2>&1 || die "'docker compose' plugin is required"

# ---- 1. Validate .env ---------------------------------------------------------
[[ -f "$ENV_FILE" ]] || die "$ENV_FILE not found. Copy .env.production.example to .env and fill it in."

if grep -q "dev-owner-key-change-me" "$ENV_FILE"; then
  die "$ENV_FILE still contains the development key 'dev-owner-key-change-me'. Generate a real one: openssl rand -hex 32"
fi
if grep -Eq "CHANGE_ME" "$ENV_FILE"; then
  grep -En "CHANGE_ME" "$ENV_FILE" | sed 's/=.*/=<placeholder>/' >&2
  die "$ENV_FILE still contains CHANGE_ME placeholders (listed above)"
fi

[[ "$(get_var INREALM_ENV)" == "production" ]] || die "INREALM_ENV must be 'production'"
[[ "$(get_var INREALM_STORAGE_BACKEND)" == "s3" ]] || die "INREALM_STORAGE_BACKEND must be 's3' in production"
[[ "$(get_var INREALM_REDIS_URL)" == rediss://* ]] || die "INREALM_REDIS_URL must use rediss:// (TLS) in production"
[[ "$(get_var INREALM_DATABASE_URL)" == postgresql+psycopg://* ]] || die "INREALM_DATABASE_URL must use postgresql+psycopg://"
for v in INREALM_PUBLIC_BASE_URL INREALM_VIEWER_BASE_URL INREALM_CORS_ORIGINS; do
  [[ "$(get_var "$v")" == https://* ]] || die "$v must be an https:// origin"
done
for secret_var in INREALM_PROVISIONING_KEY INREALM_VIEWER_SECRET INREALM_CHECKOUT_SECRET; do
  secret_val="$(get_var "$secret_var")"
  (( ${#secret_val} >= 32 )) || die "$secret_var must be at least 32 characters (openssl rand -hex 32)"
done

perm="$(stat -c '%a' "$ENV_FILE" 2>/dev/null || echo 600)"
if [[ "$perm" != "600" && "$perm" != "400" ]]; then
  echo "WARNING: $ENV_FILE has mode $perm; run: chmod 600 $ENV_FILE" >&2
fi

# ---- 2. Validate Caddy config before touching running containers --------------
caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null \
  || die "Caddyfile syntax check failed: $CADDYFILE"
echo "OK: $CADDYFILE is valid"

# ---- 3. Build and start the API (migrations run first via the 'migrate' service)
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" config -q || die "docker compose config check failed"
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --build

# ---- 4. Wait for the API ---------------------------------------------------------
echo "Waiting for $HEALTH_URL (up to ${HEALTH_TIMEOUT}s)..."
deadline=$((SECONDS + HEALTH_TIMEOUT))
until [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$HEALTH_URL" || true)" == "200" ]]; do
  if (( SECONDS >= deadline )); then
    docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" logs --tail 80 migrate api >&2 || true
    die "API did not return 200 from $HEALTH_URL in ${HEALTH_TIMEOUT}s"
  fi
  sleep 2
done
echo "OK: API healthy"

# ---- 5. Validate and reload Caddy ---------------------------------------------
if [[ -f "$CADDY_MAIN_CONFIG" ]]; then
  caddy validate --config "$CADDY_MAIN_CONFIG" --adapter caddyfile >/dev/null \
    || die "Caddy main config check failed: $CADDY_MAIN_CONFIG"
  $SUDO systemctl reload caddy
  echo "OK: Caddy reloaded"
else
  echo "WARNING: $CADDY_MAIN_CONFIG not found; add this line to your Caddyfile and reload Caddy:" >&2
  echo "  import $CADDYFILE" >&2
fi

echo "Done. Verify: curl -fsS https://viewer.inrealm.cc/api/health"
