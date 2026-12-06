#!/usr/bin/env bash
# 建立（或啟動）開發用 k3s：Lima VM `zentra-k3s` + KEDA + Zentra 的 namespace / 權限 / 網路規則，
# 並產生 worker 用的 kubeconfig（deploy/k3s/kubeconfig.worker，已 gitignore）。
#
#   deploy/k3s/up.sh          重跑沒關係，每一步都是冪等的
#   limactl stop zentra-k3s   關掉 VM（資料保留）
#   limactl delete zentra-k3s 整台刪掉
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VM=zentra-k3s
KEDA_VERSION=2.16.1

if ! limactl list -q | grep -qx "$VM"; then
  limactl create --name "$VM" --tty=false "$HERE/lima.yaml"
fi
limactl start "$VM" >/dev/null 2>&1 || limactl start "$VM"

export KUBECONFIG="$HOME/.lima/$VM/copied-from-guest/kubeconfig.yaml"
until kubectl get --raw /readyz >/dev/null 2>&1; do sleep 2; done
kubectl wait --for=condition=Ready node --all --timeout=180s

# KEDA：依工作量自動增減容器（0 到 N）。版本固定，升級時改上面的 KEDA_VERSION。
kubectl apply --server-side --force-conflicts \
  -f "https://github.com/kedacore/keda/releases/download/v${KEDA_VERSION}/keda-${KEDA_VERSION}.yaml" >/dev/null
kubectl -n keda rollout status deploy/keda-operator --timeout=300s
kubectl -n keda rollout status deploy/keda-metrics-apiserver --timeout=300s

kubectl apply -f "$HERE/manifests/"
# 預設 ServiceAccount 不掛 token：容器裡不能有任何 k3s 憑證（CLAUDE.md 底線）。
# 它是 namespace 建好後才由 k3s 補上的，所以用 patch，不放進 manifest。
until kubectl -n zentra-agents get serviceaccount default >/dev/null 2>&1; do sleep 1; done
kubectl -n zentra-agents patch serviceaccount default -p '{"automountServiceAccountToken": false}' >/dev/null

# worker 的 kubeconfig：只有 zentra-agents namespace 的權限。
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
    server: https://host.docker.internal:16443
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

echo "k3s ready. admin: export KUBECONFIG=$KUBECONFIG"
echo "worker kubeconfig: $OUT"
