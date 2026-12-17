#!/usr/bin/env bash
# 建立（或啟動）k3s：macOS 是開發用的 Lima VM `zentra-k3s`；Linux 直接裝在主機上（正式環境）。再加上 KEDA + Zentra 的 namespace / 權限 / 網路規則，
# 並產生 worker 用的 kubeconfig（deploy/k3s/kubeconfig.worker，已 gitignore）。
#
#   deploy/k3s/up.sh          重跑沒關係，每一步都是冪等的
#   limactl stop zentra-k3s   關掉 VM（資料保留）
#   limactl delete zentra-k3s 整台刪掉
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VM=zentra-k3s
KEDA_VERSION=2.16.1
#: 和 lima.yaml 的版本一致。
K3S_VERSION="v1.31.4+k3s1"
#: k3s API 在主機上的 port：Linux 就是 k3s 自己聽的 16443；macOS 是 VM 轉出來的 26443（lima.yaml，Mac 上 16443 有別的專案在用）。
API_PORT=16443

if [ "$(uname -s)" = Linux ]; then
  # ── 正式環境：Linux 主機，k3s 直接裝在主機上（deploy/README.md）─────────────────
  # compose 和 k3s 在同一台：節點直接拉 127.0.0.1:6000 的 image；worker 從容器用
  # host.docker.internal（compose 的 extra_hosts）連 k3s API。
  SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
  $SUDO mkdir -p /etc/rancher/k3s
  printf 'mirrors:\n  "localhost:6000":\n    endpoint:\n      - "http://127.0.0.1:6000"\n' \
    | $SUDO tee /etc/rancher/k3s/registries.yaml >/dev/null
  # 平台（compose 的 5 個服務，worker 約 2 GB）和監控跟 k3s 在同一台：先替它們留記憶體與 CPU，
  # 不然 k3s 以為整台都能給 Application，真的用滿時主機的 OOM 會殺到 postgres / worker。
  # 實測平台 + 監控約 3 GB（deploy/README.md）。調整：K3S_SYSTEM_RESERVED=cpu=1,memory=4Gi deploy/k3s/up.sh
  RESERVED="${K3S_SYSTEM_RESERVED:-cpu=500m,memory=3Gi}"
  CONFIG="$(printf 'kubelet-arg:\n  - system-reserved=%s\n' "$RESERVED")"
  if [ "$($SUDO cat /etc/rancher/k3s/config.yaml 2>/dev/null || true)" != "$CONFIG" ]; then
    printf '%s\n' "$CONFIG" | $SUDO tee /etc/rancher/k3s/config.yaml >/dev/null
    # 已經裝好的 k3s 要重啟才會讀；重啟 k3s 不會停掉跑著的容器
    if command -v k3s >/dev/null 2>&1; then echo "k3s: reserving $RESERVED for the platform (restarting k3s)"; $SUDO systemctl restart k3s; fi
  fi
  if ! command -v k3s >/dev/null 2>&1; then
    curl -sfL https://get.k3s.io | $SUDO INSTALL_K3S_VERSION="$K3S_VERSION" INSTALL_K3S_EXEC="server \
      --write-kubeconfig-mode 600 \
      --https-listen-port 16443 \
      --tls-san host.docker.internal --tls-san 127.0.0.1 \
      --disable traefik --disable servicelb \
      --kubelet-arg=pod-max-pids=256" sh -
  fi
  # k3s 的管理者憑證只有 root 讀得到；複製一份給跑安裝的人（只有他讀得到），之後的腳本用它（deploy/lib.sh）。
  until $SUDO test -s /etc/rancher/k3s/k3s.yaml; do sleep 2; done
  mkdir -p "$HOME/.kube"
  $SUDO install -m 600 -o "$(id -u)" -g "$(id -g)" /etc/rancher/k3s/k3s.yaml "$HOME/.kube/zentra-admin.yaml"
  export KUBECONFIG="$HOME/.kube/zentra-admin.yaml"
else
  API_PORT=26443
  if ! limactl list -q | grep -qx "$VM"; then
    limactl create --name "$VM" --tty=false "$HERE/lima.yaml"
  elif ! grep -q "hostPort: 18080" "$HOME/.lima/$VM/lima.yaml" || ! grep -q "hostPort: 10250" "$HOME/.lima/$VM/lima.yaml" \
      || ! grep -q "hostPort: $API_PORT" "$HOME/.lima/$VM/lima.yaml"; then
    # 這台 VM 建立時還沒有 Application 的入口（18080）、監控要的 kubelet（10250），或 k3s API 還轉到舊的 16443。
    # 轉出的 port 只能關機改設定，所以重開一次。和 lima.yaml 的 portForwards 保持一致。
    echo "adding forwarded ports to $VM (restarts the VM once)"
    limactl stop "$VM" >/dev/null 2>&1 || true
    limactl edit "$VM" --tty=false --set '.portForwards = [
      {"guestPort": 16443, "hostIP": "127.0.0.1", "hostPort": '"$API_PORT"'},
      {"guestPort": 18080, "hostIP": "127.0.0.1", "hostPort": 18080},
      {"guestPort": 10250, "hostIP": "127.0.0.1", "hostPort": 10250},
      {"guestPortRange": [1, 65535], "ignore": true}]'
  fi
  limactl start "$VM" >/dev/null 2>&1 || limactl start "$VM"
  # Lima 複製出來的 kubeconfig 寫的是 VM 裡的 16443；換成主機上的 port，放在和 Linux 一樣的位置（deploy/lib.sh）。
  COPIED="$HOME/.lima/$VM/copied-from-guest/kubeconfig.yaml"
  until [ -s "$COPIED" ]; do sleep 2; done
  mkdir -p "$HOME/.kube"
  (umask 077; sed "s#https://127.0.0.1:16443#https://127.0.0.1:$API_PORT#" "$COPIED" > "$HOME/.kube/zentra-admin.yaml")
  export KUBECONFIG="$HOME/.kube/zentra-admin.yaml"
fi
until kubectl get --raw /readyz >/dev/null 2>&1; do sleep 2; done
kubectl wait --for=condition=Ready node --all --timeout=180s

# KEDA：依工作量自動增減容器（0 到 N）。版本固定，升級時改上面的 KEDA_VERSION。
kubectl apply --server-side --force-conflicts \
  -f "https://github.com/kedacore/keda/releases/download/v${KEDA_VERSION}/keda-${KEDA_VERSION}.yaml" >/dev/null
kubectl -n keda rollout status deploy/keda-operator --timeout=300s
kubectl -n keda rollout status deploy/keda-metrics-apiserver --timeout=300s

# 舊版把 Application 權限寫成 zentra-apps 裡的 Role；現在是 ClusterRole zentra-app-manager（每個專案綁一份）。
# RoleBinding 的 roleRef 不能改，舊的要先刪。
kubectl -n zentra-apps delete rolebinding zentra-worker --ignore-not-found >/dev/null 2>&1 || true
kubectl -n zentra-apps delete role zentra-worker --ignore-not-found >/dev/null 2>&1 || true
kubectl apply -f "$HERE/manifests/"
# alloy 把 Application 的 log 推到哪個 Loki（monitoring/README.md）。順序：環境變數 LOKI_PUSH_URL
# > 這台已經設好的值 > 預設（macOS：Lima VM 看主機是 host.lima.internal；Linux：同一台主機的 :3100）。
LOKI_URL="${LOKI_PUSH_URL:-$(kubectl -n zentra-monitoring get configmap alloy-target -o jsonpath='{.data.LOKI_PUSH_URL}' 2>/dev/null || true)}"
if [ "$(uname -s)" = Linux ]; then
  case "$LOKI_URL" in ""|*host.lima.internal*)
    NODE_IP="$(kubectl get node -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')"
    LOKI_URL="http://$NODE_IP:3100/loki/api/v1/push" ;;
  esac
fi
LOKI_URL="${LOKI_URL:-http://host.lima.internal:3100/loki/api/v1/push}"
if [ "$(kubectl -n zentra-monitoring get configmap alloy-target -o jsonpath='{.data.LOKI_PUSH_URL}' 2>/dev/null || true)" != "$LOKI_URL" ]; then
  kubectl -n zentra-monitoring create configmap alloy-target --from-literal=LOKI_PUSH_URL="$LOKI_URL" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kubectl -n zentra-monitoring rollout restart deploy/alloy >/dev/null 2>&1 || true
fi
echo "application logs go to $LOKI_URL"
# 預設 ServiceAccount 不掛 token：容器裡不能有任何 k3s 憑證（CLAUDE.md 底線）。
# 它是 namespace 建好後才由 k3s 補上的，所以用 patch，不放進 manifest。
until kubectl -n zentra-agents get serviceaccount default >/dev/null 2>&1; do sleep 1; done
kubectl -n zentra-agents patch serviceaccount default -p '{"automountServiceAccountToken": false}' >/dev/null
until kubectl -n zentra-apps get serviceaccount default >/dev/null 2>&1; do sleep 1; done
kubectl -n zentra-apps patch serviceaccount default -p '{"automountServiceAccountToken": false}' >/dev/null

# Application 的入口（manifests/40-ingress.yaml）。第一次要下載 chart 與 image，給久一點。
until kubectl -n zentra-ingress get deploy zentra-traefik >/dev/null 2>&1; do sleep 2; done
kubectl -n zentra-ingress rollout status deploy/zentra-traefik --timeout=300s

# worker 的 kubeconfig：zentra-agents、zentra-apps 與專案 namespace（zentra-apps-*）的權限。
# worker 在 compose 裡，從容器看主機是 host.docker.internal（k3s 憑證已含這個名字）。
until [ -n "$(kubectl -n zentra-agents get secret zentra-worker-token -o jsonpath='{.data.token}' 2>/dev/null)" ]; do sleep 1; done
TOKEN="$(kubectl -n zentra-agents get secret zentra-worker-token -o jsonpath='{.data.token}' | base64 -d)"
CA="$(kubectl -n zentra-agents get secret zentra-worker-token -o jsonpath='{.data.ca\.crt}')"
OUT="$HERE/kubeconfig.worker"
umask 077
cat > "$OUT" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: zentra-k3s
  cluster:
    server: https://host.docker.internal:$API_PORT
    certificate-authority-data: $CA
users:
- name: zentra-worker
  user:
    token: $TOKEN
contexts:
- name: zentra-worker
  context: { cluster: zentra-k3s, user: zentra-worker, namespace: zentra-agents }
current-context: zentra-worker
EOF

# 監控主機的 Prometheus 用的唯讀憑證（manifests/50-monitoring.yaml）：只能讀數字。
# 監控主機在別台時，把這兩個檔案複製到那台的 monitoring/server/k3s/（monitoring/README.md）。
until [ -n "$(kubectl -n zentra-monitoring get secret zentra-metrics-reader-token -o jsonpath='{.data.token}' 2>/dev/null)" ]; do sleep 1; done
MON="$HERE/../../monitoring/server/k3s"
mkdir -p "$MON"
kubectl -n zentra-monitoring get secret zentra-metrics-reader-token -o jsonpath='{.data.token}' | base64 -d > "$MON/token"
kubectl -n zentra-monitoring get secret zentra-metrics-reader-token -o jsonpath='{.data.ca\.crt}' | base64 -d > "$MON/ca.crt"
chmod 755 "$MON"; chmod 644 "$MON/token" "$MON/ca.crt"   # Prometheus 容器以 nobody 讀（上面 umask 077 建出來的資料夾是 700）

echo "k3s ready. admin: export KUBECONFIG=$KUBECONFIG"
echo "worker kubeconfig: $OUT"
