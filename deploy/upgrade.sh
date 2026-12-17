#!/usr/bin/env bash
# 升級 Zentra（deploy/README.md〈升級〉）。
#
#   deploy/upgrade.sh [VERSION] [--no-backup]
#
#   VERSION     要升到的版本標記（例 v0.4.0、v0.5.0-rc.1）。省略 = 最新的正式版標記；還沒有任何標記就是 origin/main 的最新版
#   --no-backup 不先備份（不建議）
#
# 1. 先備份（backups/zentra-<時間>）
# 2. 抓新版程式（git）
# 3. 建新 image → 用新 image 跑資料庫遷移 → 換上新版的 app、worker
# 4. 套用 k3s 的新設定（有用 k3s 的話）
# 5. 確認服務活著、版本對。不對就印出怎麼用第 1 步的備份退回去
. "$(dirname "$0")/lib.sh"

TARGET=""; BACKUP=1
while [ $# -gt 0 ]; do
  case "$1" in
    --no-backup) BACKUP=0; shift ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    -*) die "unknown option $1 (see --help)" ;;
    *) TARGET="$1"; shift ;;
  esac
done
[ -f "$ENV_FILE" ] || die "no .env: is Zentra installed here? (deploy/install.sh)"
[ -z "$(git status --porcelain --untracked-files=no)" ] \
  || die "this checkout has local changes (git status), e.g. an edited monitoring/server/prometheus/prometheus.yml: git stash, upgrade, then git stash pop"

before_ref="$(git rev-parse HEAD)"
before_version="$(cat VERSION 2>/dev/null || echo unknown)"

backup_dir=""
if [ "$BACKUP" = 1 ]; then
  backup_dir="$ROOT/backups/zentra-$(date -u +%Y%m%d-%H%M%S)-before-upgrade"
  deploy/backup.sh --dest "$backup_dir"
fi

log "fetching the new version"
git fetch --quiet --tags origin
if [ -z "$TARGET" ]; then
  # 只挑正式版（v1.2.3）：測試版（v1.2.3-rc.1）要指名。git 的版本排序會把 v1.2.3-rc.1 排在 v1.2.3 後面。
  TARGET="$(git tag -l 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n1 || true)"
fi
if [ -n "$TARGET" ]; then
  git rev-parse -q --verify "$TARGET^{commit}" >/dev/null || die "no version $TARGET (git tag -l 'v*')"
  git -c advice.detachedHead=false checkout --quiet "$TARGET"
else
  TARGET="origin/main"
  git checkout --quiet main
  git merge --ff-only --quiet origin/main
fi
after_version="$(cat VERSION 2>/dev/null || echo unknown)"
log "upgrading $before_version -> $after_version ($TARGET)"

rollback_help() {
  warn "the upgrade did not finish. To go back to $before_version:"
  echo "  git checkout $before_ref" >&2
  if [ -n "$backup_dir" ]; then
    echo "  deploy/restore.sh $backup_dir --yes" >&2
  fi
}
trap 'rollback_help' ERR

log "building images"
docker build -q -t zentra/agent-base:1.0 -f docker/agent-base.Dockerfile . >/dev/null
compose build -q
log "migrating the database"
migrate
log "restarting with the new version"
compose up -d --remove-orphans
wait_healthy
if k3s_configured; then
  log "applying the k3s settings"
  deploy/k3s/up.sh
  compose up -d
  wait_healthy
fi

running="$(curl -s localhost:8000/healthz | python3 -c 'import json, sys; print(json.load(sys.stdin).get("version", ""))')"
[ "$running" = "$after_version" ] || { warn "running version is $running, expected $after_version"; rollback_help; exit 1; }
trap - ERR
log "Zentra $running is running"
[ -z "$backup_dir" ] || echo "Backup taken before the upgrade: $backup_dir"
