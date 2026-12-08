# deploy/*.sh 共用的小工具（deploy/README.md）。用 `. "$(dirname "$0")/lib.sh"` 載入。
# shellcheck shell=bash

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
ENV_FILE="$ROOT/.env"
OS="$(uname -s)"

log() { printf '\033[1m==> %s\033[0m\n' "$*" >&2; }
warn() { printf '\033[33m!!  %s\033[0m\n' "$*" >&2; }
die() { printf '\033[31mxx  %s\033[0m\n' "$*" >&2; exit 1; }

compose() { docker compose "$@"; }
# Linux 有 sha256sum，macOS 有 shasum；輸出格式一樣。
sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }

# .env 裡某個鍵的值（沒有就空字串）。只讀第一個符合的行，去掉前後引號。
env_get() {
  [ -f "$ENV_FILE" ] || { echo ""; return; }
  local line
  line="$(grep -E "^$1=" "$ENV_FILE" | head -n1 || true)"
  line="${line#*=}"; line="${line%\"}"; line="${line#\"}"
  printf '%s' "$line"
}

# 設定 .env 的某個鍵：已經有就改掉、沒有就加在最後。值不能有換行。
env_set() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp "$ENV_FILE.XXXXXX")"
  if grep -qE "^$key=" "$ENV_FILE"; then
    awk -v k="$key" -v v="$value" 'BEGIN{FS=OFS="="} $1==k && !done {print k "=" v; done=1; next} {print}' \
      "$ENV_FILE" > "$tmp"
  else
    cat "$ENV_FILE" > "$tmp"; printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  chmod 600 "$tmp"; mv "$tmp" "$ENV_FILE"
}

# 只在還沒設（或是空的）時才設：重跑安裝不會蓋掉已經有的金鑰。
env_default() { [ -n "$(env_get "$1")" ] || env_set "$1" "$2"; }

random_token() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }
random_hex() { python3 -c 'import secrets; print(secrets.token_hex(16))'; }
fernet_key() { python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'; }

# compose 的專案名（volume 名稱的前綴，例 zentra_pgdata）。
project_name() { compose config --format json | python3 -c 'import json, sys; print(json.load(sys.stdin)["name"])'; }
volume_exists() { docker volume inspect "$(project_name)_$1" >/dev/null 2>&1; }

# k3s 的管理者 kubeconfig：Linux 是 up.sh 複製給跑安裝的人的那份；macOS 是 Lima VM 的。
kubeconfig_admin() {
  if [ "$OS" = Linux ]; then echo "$HOME/.kube/zentra-admin.yaml"
  else echo "$HOME/.lima/zentra-k3s/copied-from-guest/kubeconfig.yaml"; fi
}
k3s_configured() { [ -n "$(env_get ZENTRA_KUBECONFIG_FILE)" ] && [ -s "$(kubeconfig_admin)" ]; }
kube() { KUBECONFIG="$(kubeconfig_admin)" kubectl "$@"; }

# 這台機器對外（預設路由）的 IP。k3s 的 Pod 從這個 IP 連得到 compose 發布的 port。
node_ip() {
  if [ "$OS" = Linux ]; then
    ip -4 route get 1.1.1.1 | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}'
  else
    echo "192.168.5.2"   # Lima VM 看主機
  fi
}

# 跟著機器走的設定（換一台機器還原時要重算）：Linux 上 Pod 從節點 IP 連得到 compose 發布的 port。
# netguard 確認「連不到 app 的 8000」才放程式啟動；Docker 的網段（172.16.0.0/12）也擋掉，
# Application 怎麼開連外都碰不到 compose 的容器。macOS（Lima VM）用程式裡的預設值。
set_machine_env() {
  [ "$OS" = Linux ] || return 0
  local ip; ip="$(node_ip)"
  env_set K3S_ISOLATION_PROBE "$ip:8000"
  env_set APPS_EGRESS_DENY_CIDRS "$ip/32,172.16.0.0/12,10.42.0.0/16,10.43.0.0/16,169.254.0.0/16"
}

wait_healthy() {
  local i
  for i in $(seq 1 90); do
    curl -sf localhost:8000/healthz >/dev/null 2>&1 && return 0
    sleep 2
  done
  die "app did not become healthy; check: docker compose logs app"
}

# 先用新的 image 跑資料庫遷移（app 還沒換版之前），再換上新版。
migrate() { compose run --rm --no-deps -T app python -m apps.api.migrations; }

# 用 .env 的管理者 token 打 /v1。api METHOD PATH [JSON]
api() {
  local token; token="$(env_get ZENTRA_ADMIN_TOKEN)"
  if [ -n "${3:-}" ]; then
    curl -sS -X "$1" "localhost:8000/v1$2" -H "Authorization: Bearer $token" -H 'content-type: application/json' -d "$3"
  else
    curl -sS -X "$1" "localhost:8000/v1$2" -H "Authorization: Bearer $token"
  fi
}

# psql 查詢，一行一筆、欄位用 | 分隔。
sql() {
  compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -F "|" -c "$1"' _ "$1"
}

# 搬 Application 硬碟用的暫時 Pod（同 namespace、掛同一個 PVC，符合 Pod Security restricted）。
# copy_pod_start NAMESPACE APP  → 印出 Pod 名稱
COPY_IMAGE="docker.io/library/busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"
copy_pod_start() {
  local ns="$1" app="$2" pod="zentra-copy-$2"
  kube -n "$ns" delete pod "$pod" --ignore-not-found --wait=true >/dev/null
  kube apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $pod
  namespace: $ns
  labels: { app.kubernetes.io/name: zentra-volume-copy }
spec:
  automountServiceAccountToken: false
  enableServiceLinks: false
  restartPolicy: Never
  securityContext:
    runAsNonRoot: true
    runAsUser: 65534
    runAsGroup: 65534
    seccompProfile: { type: RuntimeDefault }
  containers:
  - name: copy
    image: $COPY_IMAGE
    command: ["sleep", "3600"]
    resources:
      limits: { cpu: 200m, memory: 64Mi }
      requests: { cpu: 10m, memory: 16Mi }
    securityContext:
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities: { drop: ["ALL"] }
    volumeMounts: [{ name: data, mountPath: /data }]
  volumes:
  - name: data
    persistentVolumeClaim: { claimName: app-$app-data }
EOF
  kube -n "$ns" wait --for=condition=Ready "pod/$pod" --timeout=180s >/dev/null
  echo "$pod"
}
copy_pod_stop() { kube -n "$1" delete pod "$2" --ignore-not-found --wait=false >/dev/null; }
