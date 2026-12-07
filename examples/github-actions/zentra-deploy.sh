#!/usr/bin/env bash
# 把一個 image 部署成 Zentra Application，等到有結果為止（specs/application.md）。
#
#   ZENTRA_URL=https://zentra.example.com ZENTRA_ADMIN_TOKEN=… \
#     ./zentra-deploy.sh <application 名稱> <image> [idempotency-key]
#
# image 建議給 digest（ghcr.io/me/app@sha256:…）：部署的就是剛建好的那一個，不會被之後推的 tag 影響。
# idempotency-key 建議給 commit SHA：CI 重跑同一個 commit 不會重複部署，只會回同一筆。
# 結果：成功 exit 0；失敗 exit 1 並印出原因與 Pod 的最後幾行 log。需要 curl、jq。
set -euo pipefail

app="${1:?usage: zentra-deploy.sh <application> <image> [idempotency-key]}"
image="${2:?usage: zentra-deploy.sh <application> <image> [idempotency-key]}"
key="${3:-}"
: "${ZENTRA_URL:?set ZENTRA_URL}"
: "${ZENTRA_ADMIN_TOKEN:?set ZENTRA_ADMIN_TOKEN}"
timeout="${ZENTRA_DEPLOY_TIMEOUT:-600}"

api() {
  # 不用 -f：錯誤時也要拿到平台回的 JSON 才能把原因印出來。
  curl -sS -H "Authorization: Bearer ${ZENTRA_ADMIN_TOKEN}" -H "Content-Type: application/json" "$@"
}

headers=()
[ -n "$key" ] && headers=(-H "Idempotency-Key: ${key}")
body=$(jq -n --arg image "$image" '{image_ref: $image}')
response=$(api -X POST "${ZENTRA_URL%/}/v1/applications/${app}/deployments" ${headers[@]+"${headers[@]}"} -d "$body")
deployment=$(jq -r '.deployment_id // empty' <<<"$response")
if [ -z "$deployment" ]; then
  echo "::error::Zentra refused the deployment"
  jq . <<<"$response" >&2 || echo "$response" >&2
  exit 1
fi
echo "deployment ${deployment}: revision $(jq -r .revision <<<"$response"), $(jq -r .image_ref <<<"$response")"

deadline=$(( $(date +%s) + timeout ))
while :; do
  current=$(api "${ZENTRA_URL%/}/v1/deployments/${deployment}")
  status=$(jq -r '.status // "UNKNOWN"' <<<"$current")
  case "$status" in
    SUCCEEDED)
      endpoint=$(api "${ZENTRA_URL%/}/v1/applications/${app}" | jq -r '.endpoint // "(no public URL)"')
      echo "deployed: ${endpoint}"
      exit 0 ;;
    FAILED)
      echo "::error::deployment failed at stage $(jq -r '.error.details.stage // "?"' <<<"$current"): $(jq -r '.error.message' <<<"$current")"
      # 每個 Pod 的狀態與最後幾行 log（平台附在錯誤裡）。線上仍是原本的版本。
      jq -r '.error.details.pods[]? | "--- \(.pod) \(.waiting // .phase) restarts=\(.restarts)\n\(.log_tail)"' <<<"$current" >&2
      exit 1 ;;
    SUPERSEDED)
      echo "a newer deployment of ${app} replaced this one before it started; nothing to do"
      exit 0 ;;
    PENDING|IN_PROGRESS) ;;
    *)
      echo "::error::unexpected answer from Zentra"
      echo "$current" >&2
      exit 1 ;;
  esac
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "::error::still ${status} after ${timeout}s; check ${ZENTRA_URL%/}/console/applications/${app}"
    exit 1
  fi
  sleep 5
done
