#!/usr/bin/env bash
# 安裝 Zentra（deploy/README.md〈安裝〉）。重跑沒關係：已經有的 .env、資料、k3s 都不會被蓋掉。
#
#   deploy/install.sh [--domain apps.example.com] [--no-k3s] [--backup-daily | --no-backup-daily]
#
# 1. 檢查需要的軟體
# 2. 沒有 .env 就產生一份：管理者 token、兩把加密金鑰、資料庫密碼都是亂數，ZENTRA_ENV=production
# 3. 建 image → 資料庫遷移 → 啟動 5 個服務
# 4. 架 k3s（Linux 直接裝在主機，macOS 是 Lima VM），把 worker 接上
# 5. （要的話）每天 03:15 自動備份，留最近 7 份
# 6. 印出 Console 網址與管理者 token
. "$(dirname "$0")/lib.sh"

DOMAIN=""; WITH_K3S=1; BACKUP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN="${2:?--domain needs a value}"; shift 2 ;;
    --no-k3s) WITH_K3S=0; shift ;;
    --backup-daily) BACKUP=yes; shift ;;
    --no-backup-daily) BACKUP=no; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

# ── 1. 需要的軟體 ─────────────────────────────────────────────────────
log "checking requirements"
for cmd in docker git python3 curl; do
  command -v "$cmd" >/dev/null 2>&1 || die "$cmd is not installed"
done
docker info >/dev/null 2>&1 || die "cannot talk to Docker: is it running, and is this user allowed to use it (docker group)?"
docker compose version >/dev/null 2>&1 || die "docker compose (v2) is not installed"
if [ "$WITH_K3S" = 1 ]; then
  if [ "$OS" = Linux ]; then
    [ "$(id -u)" -eq 0 ] || command -v sudo >/dev/null 2>&1 || die "installing k3s needs root or sudo"
  else
    command -v limactl >/dev/null 2>&1 || die "macOS runs k3s in a Lima VM: brew install lima (or use --no-k3s)"
    command -v kubectl >/dev/null 2>&1 || die "kubectl is not installed: brew install kubectl"
  fi
fi

# ── 2. .env ──────────────────────────────────────────────────────────
if [ ! -f "$ENV_FILE" ]; then
  if volume_exists pgdata; then
    die "there is no .env but the database volume already exists: its password and the encryption keys are in the old .env. Put that .env back (it is in every backup), or start over with: docker compose down -v"
  fi
  log "creating .env with random keys"
  umask 077
  cp .env.example "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  password="$(random_hex)"
  env_set ZENTRA_ENV production
  env_set POSTGRES_PASSWORD "$password"
  env_set DATABASE_URL "postgresql://$(env_get POSTGRES_USER):$password@postgres:5432/$(env_get POSTGRES_DB)"
fi
env_default ZENTRA_ADMIN_TOKEN "$(random_token)"
env_default ZENTRA_SECRET_KEY "$(fernet_key)"
env_default ZENTRA_APPS_SECRET_KEY "$(fernet_key)"
[ -z "$DOMAIN" ] || env_set APPS_DOMAIN "$DOMAIN"

# ── 3. image、遷移、服務 ─────────────────────────────────────────────
log "building images (the first time takes a few minutes)"
docker build -q -t zentra/agent-base:1.0 -f docker/agent-base.Dockerfile . >/dev/null
compose build -q
log "starting the data services"
compose up -d --wait postgres redis registry
log "migrating the database"
migrate
log "starting app and worker"
compose up -d
wait_healthy

# ── 4. k3s ───────────────────────────────────────────────────────────
if [ "$WITH_K3S" = 1 ]; then
  log "setting up k3s (Applications run there; the first time takes several minutes)"
  deploy/k3s/up.sh
  env_set ZENTRA_KUBECONFIG_FILE deploy/k3s/kubeconfig.worker
  set_machine_env
  compose up -d
  wait_healthy
fi

# ── 5. 每天備份 ──────────────────────────────────────────────────────
CRON_LINE="15 3 * * * cd '$ROOT' && deploy/backup.sh --keep 7 >> '$ROOT/backups/backup.log' 2>&1"
if crontab -l 2>/dev/null | grep -qF "deploy/backup.sh"; then
  log "daily backup is already scheduled (crontab -l)"
else
  if [ -z "$BACKUP" ] && [ -t 0 ]; then
    read -r -p "Back up every day at 03:15 and keep the last 7? [Y/n] " answer
    case "$answer" in [nN]*) BACKUP=no ;; *) BACKUP=yes ;; esac
  fi
  if [ "$BACKUP" = yes ]; then
    mkdir -p backups
    (crontab -l 2>/dev/null || true; echo "$CRON_LINE") | crontab -
    log "daily backup scheduled (crontab -l to see it)"
  else
    warn "no daily backup scheduled; run deploy/backup.sh yourself, or re-run with --backup-daily"
  fi
fi

# ── 6. 完成 ──────────────────────────────────────────────────────────
host="localhost"; [ "$OS" = Linux ] && host="$(node_ip)"
version="$(curl -s localhost:8000/healthz | python3 -c 'import json, sys; print(json.load(sys.stdin).get("version", "?"))')"
cat <<EOF

Zentra $version is running.

  Console      http://$host:8000/console/login
  Admin token  $(env_get ZENTRA_ADMIN_TOKEN)

Sign in with the admin token, open Access, invite yourself as an admin, then sign in with
your email from then on. The token, the encryption keys and the database password are in
$ENV_FILE: keep a copy somewhere safe (every backup includes it). Losing the keys makes
stored secrets unreadable.
EOF
if [ "$WITH_K3S" = 1 ]; then
  cat <<EOF

  Applications http://<name>.$(env_get APPS_DOMAIN | sed 's/^$/apps.localhost/'):18080
  (point *.$(env_get APPS_DOMAIN | sed 's/^$/apps.localhost/') at this machine in DNS; see deploy/README.md)
EOF
fi
