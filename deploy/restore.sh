#!/usr/bin/env bash
# 從備份還原 Zentra（deploy/README.md〈備份與還原〉）。可以在原本的機器，也可以在一台全新的機器上
# （先 git clone，不用先跑 install.sh：這個腳本會做安裝的事，但用備份裡的 .env）。
#
#   deploy/restore.sh BACKUP_DIR [--yes]
#
# 這台已經有資料時，會先**整個清掉**（docker compose down -v，與 k3s 上 Application 的東西），要確認。
# 順序：檢查雜湊 → .env → k3s → image 倉庫 → 資料庫 → 遷移（備份可能是舊版）→ 啟動
#       → Application 的硬碟 → 每個 Application 的線上版本重新部署到 k3s。
. "$(dirname "$0")/lib.sh"

SRC=""; YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --yes) YES=1; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    -*) die "unknown option $1 (see --help)" ;;
    *) SRC="$1"; shift ;;
  esac
done
[ -n "$SRC" ] || die "usage: deploy/restore.sh BACKUP_DIR [--yes]"
SRC="$(cd "$SRC" && pwd)"
for f in env db.dump registry.tar info.json SHA256SUMS; do
  [ -f "$SRC/$f" ] || die "$SRC/$f is missing: not a Zentra backup"
done

log "checking the backup"
(cd "$SRC" && sha256 -c --quiet SHA256SUMS) || die "the backup is damaged (SHA256SUMS does not match)"
python3 - "$SRC/info.json" <<'EOF'
import json, sys
info = json.load(open(sys.argv[1]))
print(f"backup of Zentra {info['version']} from {info['created_at']}, volumes: {', '.join(info['volumes']) or 'none'}")
EOF

# ── 這台已經有東西：清掉 ─────────────────────────────────────────────
if volume_exists pgdata; then
  warn "this machine already has Zentra data. Restoring DELETES all of it (database, images, application volumes)."
  if [ "$YES" != 1 ]; then
    [ -t 0 ] || die "re-run with --yes to confirm"
    read -r -p "Type 'delete' to continue: " answer
    [ "$answer" = delete ] || die "cancelled"
  fi
  if k3s_configured && kube get --raw /readyz >/dev/null 2>&1; then
    log "removing applications from k3s"
    kube delete namespace -l zentra.io/managed=true,zentra.io/project --wait=true >/dev/null 2>&1 || true
    apps_ns="$(env_get APPS_NAMESPACE)"; apps_ns="${apps_ns:-zentra-apps}"
    kube -n "$apps_ns" delete deploy,svc,ingress,cronjob,job,secret,networkpolicy,pvc \
      -l zentra.io/managed=true --wait=true >/dev/null 2>&1 || true
  fi
  log "removing containers and volumes"
  compose down -v --remove-orphans
fi

# ── .env ────────────────────────────────────────────────────────────
if [ -f "$ENV_FILE" ] && ! cmp -s "$ENV_FILE" "$SRC/env"; then
  keep="$ENV_FILE.before-restore-$(date -u +%Y%m%d-%H%M%S)"
  cp "$ENV_FILE" "$keep"; chmod 600 "$keep"
  log "kept the current .env as $keep"
fi
umask 077
cp "$SRC/env" "$ENV_FILE"; chmod 600 "$ENV_FILE"

# ── k3s（備份裡用了才架）──────────────────────────────────────────────
if [ -n "$(env_get ZENTRA_KUBECONFIG_FILE)" ]; then
  log "setting up k3s"
  deploy/k3s/up.sh
  set_machine_env
fi

# ── image 倉庫、資料庫 ──────────────────────────────────────────────
log "building images"
docker build -q -t zentra/agent-base:1.0 -f docker/agent-base.Dockerfile . >/dev/null
compose build -q
compose up -d --wait postgres redis registry
log "restoring the image registry"
compose stop registry >/dev/null
compose run --rm --no-deps -T --entrypoint sh registry \
  -c 'rm -rf /var/lib/registry/* && tar -C /var/lib/registry -xf -' < "$SRC/registry.tar"
compose up -d --wait registry
log "restoring the database"
# 先建回其他資料庫帳號（例 監控的 zentra_monitor），db.dump 裡有授權給它們的 GRANT。
# 舊的備份沒有 roles.sql → 不還原授權（--no-privileges），監控帳號照 monitoring/README.md B-1 重建。
privileges=""
if [ -s "$SRC/roles.sql" ]; then
  compose exec -T postgres sh -c 'psql -q -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=0' < "$SRC/roles.sql" >/dev/null 2>&1 || true
elif [ ! -f "$SRC/roles.sql" ]; then
  privileges="--no-privileges"
  warn "this backup has no roles.sql (older version): other database accounts and their grants are not restored"
fi
compose exec -T postgres sh -c "pg_restore -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" --no-owner $privileges --exit-on-error" \
  < "$SRC/db.dump"
log "migrating the database (the backup may be from an older version)"
migrate
compose up -d
wait_healthy

# ── Application 的硬碟 ──────────────────────────────────────────────
volumes="$(python3 -c 'import json, sys; print("\n".join(json.load(open(sys.argv[1]))["volumes"]))' "$SRC/info.json")"
default_ns="$(env_get APPS_NAMESPACE)"; default_ns="${default_ns:-zentra-apps}"
if [ -n "$volumes" ]; then
  k3s_configured || die "the backup has application volumes but k3s is not set up"
  while read -r app; do
    row="$(sql "SELECT COALESCE(p.namespace, ''), p.name, a.volume_gib FROM applications a JOIN projects p ON p.id = a.project_id WHERE a.name = '$app'")"
    [ -n "$row" ] || { warn "volume of $app: the application is not in the database; skipped"; continue; }
    IFS='|' read -r ns project gib <<< "$row"
    ns="${ns:-$default_ns}"
    log "volume of $app"
    if [ "$ns" != "$default_ns" ]; then
      # 專案的 namespace 平常由 worker 建；這裡先建好（同樣的標籤），worker 部署時會補上其他東西。
      kube get namespace "$ns" >/dev/null 2>&1 || kube create namespace "$ns" >/dev/null
      kube label --overwrite namespace "$ns" pod-security.kubernetes.io/enforce=restricted \
        pod-security.kubernetes.io/enforce-version=v1.31 zentra.io/managed=true "zentra.io/project=$project" >/dev/null
    fi
    kube apply -f - >/dev/null <<EOF
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: app-$app-data
  namespace: $ns
  labels: { zentra.io/managed: "true", zentra.io/app: "$app" }
spec:
  accessModes: [ReadWriteOnce]
  resources: { requests: { storage: ${gib}Gi } }
EOF
    pod="$(copy_pod_start "$ns" "$app")"
    kube -n "$ns" exec -i "$pod" -- sh -c 'rm -rf /data/* /data/.[!.]* 2>/dev/null; tar -C /data -xf -' \
      < "$SRC/volumes/$app.tar"
    copy_pod_stop "$ns" "$pod"
  done <<< "$volumes"
fi

# ── 每個 Application 的線上版本重新部署 ─────────────────────────────
rows="$(sql "SELECT a.name, r.number FROM applications a JOIN application_revisions r ON r.id = a.live_revision_id WHERE a.deleting_at IS NULL ORDER BY a.name")"
failed=0
if [ -n "$rows" ]; then
  k3s_configured || die "the backup has applications but k3s is not set up"
  ids=()
  while IFS='|' read -r app number; do
    id="$(api POST "/applications/$app/rollback" "{\"revision\": $number}" \
      | python3 -c 'import json, sys; print(json.load(sys.stdin).get("deployment_id", ""))')"
    [ -n "$id" ] || { warn "could not redeploy $app"; failed=1; continue; }
    log "redeploying $app (revision $number)"
    ids+=("$app|$id")
  done <<< "$rows"
  for item in "${ids[@]+"${ids[@]}"}"; do
    IFS='|' read -r app id <<< "$item"
    status=""
    for _ in $(seq 1 200); do
      status="$(api GET "/deployments/$id" | python3 -c 'import json, sys; print(json.load(sys.stdin).get("status", ""))')"
      case "$status" in SUCCEEDED|FAILED|SUPERSEDED) break ;; esac
      sleep 3
    done
    printf '  %-30s %s\n' "$app" "$status" >&2
    [ "$status" = SUCCEEDED ] || failed=1
  done
fi

echo
log "restored from $SRC"
[ "$failed" = 0 ] || warn "some applications did not come back; see the Console (Applications) for their deployments"
echo "Sign in as before: the accounts, admin token and keys are the ones in the backup."
