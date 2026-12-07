#!/usr/bin/env bash
# worker 容器的進入點（compose.yaml）：同一個容器跑兩個 Celery worker 行程。
#
#   main     q.run、q.build：Run 派工、發布、容器、Application 部署 / 刪除 / 排程（慢，一次可以佔好幾分鐘）。
#            帶 -B（embedded beat），所以平台上只能有一個 main。
#   inspect  q.inspect：查 Application 的狀態、log、用量（快，api 同步等結果、15 秒逾時）。
#            自己的名額：部署把 main 的名額佔滿時，查詢不用排在後面（test/performance/CAPACITY.md 的 E）。
#            用執行緒不用子行程：查詢都在等 k3s 回應，一個行程開幾條執行緒就夠，省下每個子行程約 150 MB。
#
# 任一個行程結束，整個容器就結束（不留半套）；docker stop 的 SIGTERM 轉給兩個行程，讓它們把手上的任務做完。
set -euo pipefail

celery -A apps.worker.celery_app worker -n "main@%h" -Q q.run,q.build -l info \
    --concurrency "${WORKER_CONCURRENCY:-10}" -B --schedule /tmp/celerybeat-schedule &
main=$!
celery -A apps.worker.celery_app worker -n "inspect@%h" -Q q.inspect -l info \
    --pool threads --concurrency "${INSPECT_CONCURRENCY:-8}" &
inspect=$!

trap 'kill -TERM "$main" "$inspect" 2>/dev/null; wait' TERM INT
set +e
wait -n "$main" "$inspect"
status=$?
kill -TERM "$main" "$inspect" 2>/dev/null
wait
exit "$status"
