#!/usr/bin/env bash
#
# Deploy Ratel 360 to the VPS.
#
#   ./infrastructure/deploy.sh            # frontend + backend
#   ./infrastructure/deploy.sh frontend   # static admin site only
#   ./infrastructure/deploy.sh backend    # API container only
#
# Credentials come from .env.deployment in the repo root (git-ignored):
#   SERVER_IP: user@host
#   SSH_PASSWORD: ...
#
# The frontend is a static Vite build served by nginx from WEB_ROOT; the
# backend is a Docker container. They deploy by completely separate paths,
# which is why rebuilding only the container leaves the site stale.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_ROOT/.env.deployment"

WEB_ROOT="/var/www/html/ratel"
REMOTE_REPO="/opt/ratel-attendance"
CONTAINER="ratel-attendance-app"
IMAGE="ratel-attendance:latest"
NETWORK="ratel-attendance_ratel-network"
SITE_URL="https://attendance.ratelplus.net.ng"

TARGET="${1:-all}"
case "$TARGET" in
  all|frontend|backend) ;;
  *) echo "usage: $0 [all|frontend|backend]" >&2; exit 2 ;;
esac

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$1"; }
ok()   { printf '    \033[0;32m✓\033[0m %s\n' "$1"; }
die()  { printf '\n\033[0;31mERROR:\033[0m %s\n' "$1" >&2; exit 1; }

# ── Credentials ───────────────────────────────────────────────────────────────
[ -f "$ENV_FILE" ] || die "missing $ENV_FILE (expected SERVER_IP and SSH_PASSWORD)"

# Accepts either "KEY: value" or "KEY=value".
read_key() {
  sed -n -e "s/^$1[[:space:]]*[:=][[:space:]]*//p" "$ENV_FILE" | head -1 | tr -d '\r'
}

SERVER="$(read_key SERVER_IP)"
SSHPASS="$(read_key SSH_PASSWORD)"
export SSHPASS
[ -n "$SERVER" ]  || die "SERVER_IP not set in $ENV_FILE"
[ -n "$SSHPASS" ] || die "SSH_PASSWORD not set in $ENV_FILE"

command -v sshpass >/dev/null || die "sshpass not installed (brew install sshpass)"

# sshpass -e reads SSHPASS from the environment, keeping it out of the
# process list that -p would expose.
remote() { sshpass -e ssh -o StrictHostKeyChecking=no "$SERVER" "$@"; }
push()   { sshpass -e scp -o StrictHostKeyChecking=no "$1" "$SERVER:$2"; }

log "Checking connection to $SERVER"
remote true || die "cannot reach $SERVER over ssh"
ok "connected"

# ── Frontend ──────────────────────────────────────────────────────────────────
deploy_frontend() {
  log "Building admin site"
  ( cd "$REPO_ROOT/desktop" && npm run build ) \
    || die "frontend build failed — not deploying a broken bundle"

  local dist="$REPO_ROOT/desktop/dist"
  [ -f "$dist/index.html" ] || die "no $dist/index.html after build"
  ok "built $(grep -o '<title>[^<]*</title>' "$dist/index.html")"

  log "Backing up current site"
  local stamp backup
  stamp="$(date +%Y%m%d-%H%M%S)"
  backup="ratel-www-backup-$stamp.tar.gz"
  remote "tar -czf \"\$HOME/$backup\" -C \"$(dirname "$WEB_ROOT")\" \"$(basename "$WEB_ROOT")\""
  ok "saved ~/$backup on the server"

  log "Uploading build"
  local tarball="/tmp/ratel-dist-$stamp.tar.gz"
  # COPYFILE_DISABLE stops macOS tar emitting ._* AppleDouble files, and
  # --no-xattrs stops it embedding macOS xattrs that GNU tar on the server
  # then warns about on every single file.
  COPYFILE_DISABLE=1 tar --no-xattrs -czf "$tarball" -C "$dist" .
  push "$tarball" "/tmp/$(basename "$tarball")"
  rm -f "$tarball"

  # --no-overwrite-dir leaves WEB_ROOT's own mode/owner alone; it belongs to
  # www-data and chmod'ing it would fail the whole extraction.
  remote "set -e
    tar -xzf '/tmp/$(basename "$tarball")' -C '$WEB_ROOT' \
      --no-same-owner --no-same-permissions --no-overwrite-dir
    rm -f '/tmp/$(basename "$tarball")' '$WEB_ROOT'/._* '$WEB_ROOT'/assets/._*
  "
  ok "extracted into $WEB_ROOT"
}

# ── Backend ───────────────────────────────────────────────────────────────────
deploy_backend() {
  log "Checking local commits are pushed"
  local head upstream
  head="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  upstream="$(git -C "$REPO_ROOT" rev-parse '@{u}' 2>/dev/null || echo none)"
  if [ "$head" != "$upstream" ]; then
    echo "    WARNING: HEAD differs from origin — the server pulls from git,"
    echo "    so unpushed backend commits will NOT be deployed."
  else
    ok "HEAD matches origin"
  fi

  log "Rebuilding and restarting the API container"
  remote "set -e
    cd '$REMOTE_REPO'
    git pull origin main
    cd backend
    docker build -t '$IMAGE' . -q
    docker stop '$CONTAINER' >/dev/null 2>&1 || true
    docker rm '$CONTAINER'   >/dev/null 2>&1 || true
    docker run -d --name '$CONTAINER' \
      --network '$NETWORK' \
      --restart unless-stopped \
      -p 8000:8000 \
      --env-file '$REMOTE_REPO/.env' \
      '$IMAGE' >/dev/null
  "
  ok "container restarted"
}

# ── Verify ────────────────────────────────────────────────────────────────────
verify() {
  log "Verifying live site"

  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' "$SITE_URL/")"
  [ "$code" = "200" ] || die "site returned HTTP $code"
  ok "site responds 200"

  local title
  title="$(curl -s "$SITE_URL/" | grep -o '<title>[^<]*</title>' || true)"
  ok "live title: ${title:-<none>}"

  # The hashed bundle name changes every build; read it out of index.html
  # rather than hardcoding it.
  local bundle
  bundle="$(curl -s "$SITE_URL/" | grep -o 'assets/index-[A-Za-z0-9_-]*\.js' | head -1 || true)"
  if [ -n "$bundle" ]; then
    code="$(curl -s -o /dev/null -w '%{http_code}' "$SITE_URL/$bundle")"
    [ "$code" = "200" ] || die "bundle $bundle returned HTTP $code"
    ok "bundle $bundle loads"
  fi

  code="$(curl -s -o /dev/null -w '%{http_code}' "$SITE_URL/api/v1/admin/overtime")"
  # 401/403 both mean the route exists and is gated; 404 means it is missing.
  case "$code" in
    401|403) ok "API reachable and authenticated (HTTP $code)" ;;
    404)     die "API route missing (HTTP 404) — backend may be stale" ;;
    *)       echo "    note: API returned HTTP $code" ;;
  esac
}

# ── Run ───────────────────────────────────────────────────────────────────────
case "$TARGET" in
  frontend) deploy_frontend ;;
  backend)  deploy_backend ;;
  all)      deploy_backend; deploy_frontend ;;
esac

verify

log "Done — hard-refresh the browser (Cmd+Shift+R) to pick up the new bundle."
