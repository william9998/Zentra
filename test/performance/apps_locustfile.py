"""Application 的流量壓測（test/performance/CAPACITY.md 的 B）：從入口（Traefik）打一個已部署的 app。

    cd test/performance
    .venv/bin/locust -f apps_locustfile.py --headless --processes 4 -u 200 -r 50 -t 60s \
        --host http://cap-web.apps.localhost:18080 --csv results/apps-b

每個使用者不停地打 `/`（hello-api 回一小段 JSON），不休息：量的是「最多撐多少」，不是真實使用者的節奏。
改 replicas 重新部署後再跑一次，看多開幾份有沒有變快。
"""

from locust import constant, task
from locust.contrib.fasthttp import FastHttpUser


class Visitor(FastHttpUser):
    wait_time = constant(0)

    @task
    def home(self) -> None:
        self.client.get("/", name="/")
