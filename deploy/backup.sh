#!/usr/bin/env bash
# 備份 Zentra（deploy/README.md〈備份與還原〉）：一個資料夾，只有擁有者讀得到。
#
#   deploy/backup.sh [--dest DIR] [--keep N]
#
#   --dest  放在哪（預設 backups/zentra-<時間>）
#   --keep  備份完只留 backups/ 底下最新的 N 份（每天的排程用 7）
#
# 內容：
#   env              .env（加密金鑰、資料庫密碼、管理者 token；金鑰掉了，存著的機密就解不開）
#   db.dump          PostgreSQL（pg_dump -Fc）：Agent、Application、帳號、紀錄
#   registry.tar     平台內建的 image 倉庫：Agent 與 Application 的 image
#   volumes/<app>.tar  每個 Application 的硬碟（/data）
#   info.json        版本、時間、內容清單；SHA256SUMS 每個檔的雜湊
#
# 不停服務：資料庫是一致的快照；硬碟是「當下複製」，Application 正在寫的檔可能是寫到一半的（見 README）。
# Redis（暫存）和監控資料不備份。
. "$(dirname "$0")/lib.sh"

DEST=""; KEEP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dest) DEST="${2:?}"; shift 2 ;;
    --keep) KEEP="${2:?}"; shift 2 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[ -f "$ENV_FILE" ] || die "no .env: is Zentra installed here? (deploy/install.sh)"
compose ps --status running --services | grep -qx postgres || die "postgres is not running (docker compose up -d)"

stamp="$(date -u +%Y%m%d-%H%M%S)"
DEST="${DEST:-$ROOT/backups/zentra-$stamp}"
umask 077
mkdir -p "$DEST" "$DEST/volumes"
chmod 700 "$DEST"
started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
log "backing up to $DEST"

cp "$ENV_FILE" "$DEST/env"

log "database"
compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$DEST/db.dump"
# 其他資料庫帳號（例 監控的 zentra_monitor，monitoring/README.md）不在 pg_dump 裡，但 db.dump 有授權給它們的 GRANT：
# 另存一份（含密碼雜湊），還原時先建回來。平台自己的帳號還原時本來就有，不存。
compose exec -T postgres sh -c 'pg_dumpall -U "$POSTGRES_USER" --roles-only' \
  | grep -E '^(CREATE|ALTER) ROLE|^GRANT ' | grep -vE "ROLE \"?$(env_get POSTGRES_USER)\"?( |;)" > "$DEST/roles.sql" || true

log "image registry"
compose exec -T registry tar -C /var/lib/registry -cf - . > "$DEST/registry.tar"

volumes=()
rows="$(sql "SELECT a.name, COALESCE(p.namespace, '') FROM applications a JOIN projects p ON p.id = a.project_id WHERE a.volume_gib IS NOT NULL AND a.deleting_at IS NULL ORDER BY a.name")"
if [ -n "$rows" ]; then
  if k3s_configured; then
    default_ns="$(env_get APPS_NAMESPACE)"; default_ns="${default_ns:-zentra-apps}"
    while IFS='|' read -r app ns; do
      ns="${ns:-$default_ns}"
      if ! kube -n "$ns" get pvc "app-$app-data" >/dev/null 2>&1; then
        warn "volume of $app: not on k3s (never deployed?); skipped"
        continue
      fi
      log "volume of $app"
      pod="$(copy_pod_start "$ns" "$app")"
      kube -n "$ns" exec "$pod" -- tar -C /data -cf - . > "$DEST/volumes/$app.tar"
      copy_pod_stop "$ns" "$pod"
      volumes+=("$app")
    done <<< "$rows"
  else
    warn "applications have volumes but k3s is not set up here; volumes skipped"
  fi
fi

version="$(curl -s localhost:8000/healthz | python3 -c 'import json, sys; print(json.load(sys.stdin).get("version", "unknown"))' 2>/dev/null || echo unknown)"
python3 - "$DEST/info.json" "$version" "$started" "$(git rev-parse --short HEAD 2>/dev/null || echo '')" "${volumes[@]+"${volumes[@]}"}" <<'EOF'
import json, sys
path, version, started, commit, *volumes = sys.argv[1:]
json.dump({"format": 1, "version": version, "commit": commit, "created_at": started,
           "files": ["env", "db.dump", "roles.sql", "registry.tar"] + [f"volumes/{name}.tar" for name in volumes],
           "volumes": volumes}, open(path, "w"), indent=2)
EOF
(cd "$DEST" && find . -type f ! -name SHA256SUMS | sort | while read -r f; do sha256 "$f"; done > SHA256SUMS)
log "done: $(du -sh "$DEST" | cut -f1) in $DEST"

if [ -n "$KEEP" ]; then
  parent="$(dirname "$DEST")"
  old="$(ls -1d "$parent"/zentra-* 2>/dev/null | sort -r | tail -n +"$((KEEP + 1))")"
  for dir in $old; do
    log "removing old backup $dir"
    rm -rf "$dir"
  done
fi
