"""Application 的容量測試（test/performance/CAPACITY.md）。對本機跑起來的平台與 k3s 做，不是 Locust。

    cd test/performance
    export ZENTRA_TOKEN=…                # 管理者 token（.env 的 ZENTRA_ADMIN_TOKEN）
    export KUBECONFIG=~/.lima/zentra-k3s/copied-from-guest/kubeconfig.yaml   # 量節點用（kubectl top）
    .venv/bin/python apps_capacity.py density --batch 10 --max 150
    .venv/bin/python apps_capacity.py target --replicas 2      # B 的受測 app（cap-web），再用 apps_locustfile.py 打
    .venv/bin/python apps_capacity.py deploys --count 10
    .venv/bin/python apps_capacity.py jobs --count 20
    .venv/bin/python apps_capacity.py inspect --users 20 --seconds 60 [--with-deploys 5]
    .venv/bin/python apps_capacity.py cleanup

全部的測試資源都建在專案 `cap-*` 裡、名稱 `cap-` 開頭，`cleanup` 一次收掉。結果印成表格，`--json` 另存檔。
流量（每秒請求數、P95）用 apps_locustfile.py。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

BASE = os.environ.get("ZENTRA_URL", "http://localhost:8000").rstrip("/")
TOKEN = os.environ.get("ZENTRA_TOKEN", "")
API_IMAGE = os.environ.get("CAP_API_IMAGE", "localhost:6000/apps/hello-api:net")
JOB_IMAGE = os.environ.get("CAP_JOB_IMAGE", "localhost:6000/apps/hello-cronjob:v1")
PREFIX = "cap-"

_session = threading.local()


def http() -> requests.Session:
    if not hasattr(_session, "s"):
        _session.s = requests.Session()
        if TOKEN:
            _session.s.headers["Authorization"] = f"Bearer {TOKEN}"
    return _session.s


def call(method: str, path: str, body: dict | None = None, *, ok=(200, 201, 202, 204), timeout=60) -> dict:
    response = http().request(method, BASE + "/v1" + path, json=body, timeout=timeout)
    if response.status_code not in ok:
        raise RuntimeError(f"{method} {path} → {response.status_code} {response.text[:300]}")
    return response.json() if response.content else {}


def ts(value: str | None) -> float | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(p / 100 * (len(ordered) - 1))))]


def fmt(value: float | None, unit: str = "s", digits: int = 1) -> str:
    return "-" if value is None else f"{value:.{digits}f}{unit}"


def ensure_project(name: str) -> None:
    response = http().get(f"{BASE}/v1/projects/{name}", timeout=30)
    if response.status_code == 404:
        # 不設上限：量的是節點本身能放多少，不是專案上限。
        call("POST", "/projects", {"name": name, "description": "capacity test",
                                   "quota": {"cpu": None, "memory": None, "applications": None}})


def api_spec(cpu: str, memory: str, replicas: int = 1, expose: str = "public") -> dict:
    return {"port": 8080, "health_path": "/healthz", "env": {"TEST_ENDPOINTS": "1"},
            "resources": {"cpu": cpu, "memory": memory}, "replicas": replicas, "expose": expose}


def create_app(name: str, project: str, app_type: str, spec: dict) -> None:
    response = http().get(f"{BASE}/v1/applications/{name}", timeout=30)
    if response.status_code == 200:
        return
    call("POST", "/applications", {"name": name, "type": app_type, "project": project, "spec": spec})


def deploy_and_wait(name: str, image: str, *, timeout: float = 900, spec: dict | None = None) -> dict:
    """部署一次，等到結束。回 {status, queue, run, total, error}：排隊（建立 → worker 開始）、上線（開始 → 結束）、總共。"""
    asked = time.time()
    deployment = call("POST", f"/applications/{name}/deployments",
                      {"image_ref": image, **({"spec": spec} if spec else {})})
    did = deployment["deployment_id"]
    while time.time() - asked < timeout:
        d = call("GET", f"/deployments/{did}")
        if d["status"] in ("SUCCEEDED", "FAILED", "SUPERSEDED"):
            created, started, finished = ts(d["created_at"]), ts(d.get("started_at")), ts(d.get("finished_at"))
            error = d.get("error") or {}
            return {"app": name, "status": d["status"],
                    "queue": (started - created) if started else None,
                    "run": (finished - started) if started and finished else None,
                    "total": time.time() - asked,
                    "error": (error.get("details") or {}).get("stage", "") + " " + (error.get("message") or "")[:200]
                    if error else None}
        time.sleep(1)
    return {"app": name, "status": "TIMEOUT", "queue": None, "run": None, "total": time.time() - asked,
            "error": "did not finish in time"}


def kubectl(*args: str) -> str:
    try:
        return subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def node_snapshot() -> dict:
    """節點現在：實際用量（metrics-server）、已被預留的量（requests）、Pod 數。"""
    top = kubectl("top", "node", "--no-headers").split()
    describe = kubectl("describe", "node")
    allocated = {}
    lines = describe.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("Allocated resources"):
            for row in lines[i + 1:i + 8]:
                parts = row.split()
                if parts and parts[0] in ("cpu", "memory"):
                    allocated[parts[0]] = f"{parts[1]} {parts[2]}"
    pods = len([line for line in kubectl("get", "pods", "-A", "--no-headers",
                                         "--field-selector=status.phase!=Succeeded").splitlines() if line.strip()])
    return {"cpu_used": top[1] if len(top) > 1 else "?", "cpu_used_pct": top[2] if len(top) > 2 else "?",
            "mem_used": top[3] if len(top) > 3 else "?", "mem_used_pct": top[4] if len(top) > 4 else "?",
            "cpu_requested": allocated.get("cpu", "?"), "mem_requested": allocated.get("memory", "?"),
            "pods": pods}


def probe_latency(url: str, n: int = 20) -> float | None:
    """對一個網址連打 n 次，回中位數（秒）。看「放滿之後，原本的 app 還正常嗎」。"""
    samples = []
    for _ in range(n):
        start = time.time()
        try:
            requests.get(url, timeout=5)
            samples.append(time.time() - start)
        except requests.RequestException:
            pass
    return statistics.median(samples) if samples else None


# ── A. 閒置密度 ──────────────────────────────────────────────────────────


def cmd_density(args) -> list[dict]:
    project = PREFIX + "density"
    ensure_project(project)
    rows = []
    count = 0
    print(f"start: {node_snapshot()}")
    while count < args.max:
        batch = [f"{PREFIX}d{count + i:03d}" for i in range(args.batch)]
        for name in batch:
            create_app(name, project, "api", api_spec(args.cpu, args.memory))
        with ThreadPoolExecutor(len(batch)) as pool:
            results = list(pool.map(lambda n: deploy_and_wait(n, API_IMAGE, timeout=600), batch))
        count += len(batch)
        ok = [r for r in results if r["status"] == "SUCCEEDED"]
        snap = node_snapshot()
        row = {"apps": count, "ok": len(ok), "deploy_p50": pct([r["total"] for r in results], 50),
               "deploy_max": max(r["total"] for r in results), **snap,
               "hello_api_ms": (probe_latency("http://hello-api.apps.localhost:18080/") or 0) * 1000}
        rows.append(row)
        print(f"{count:4d} apps  ok {len(ok)}/{len(batch)}  deploy p50 {fmt(row['deploy_p50'])} "
              f"max {fmt(row['deploy_max'])}  pods {snap['pods']}  cpu req {snap['cpu_requested']}  "
              f"mem req {snap['mem_requested']}  mem used {snap['mem_used']} ({snap['mem_used_pct']})  "
              f"hello-api {row['hello_api_ms']:.0f}ms", flush=True)
        failed = [r for r in results if r["status"] != "SUCCEEDED"]
        if failed:
            for r in failed:
                print(f"  FAILED {r['app']}: {r['status']} {r['error']}")
            if len(failed) == len(batch) or args.stop_on_failure:
                break
    return rows


# ── B. 流量的受測 app ────────────────────────────────────────────────


def cmd_target(args) -> dict:
    project = PREFIX + "web"
    ensure_project(project)
    name = PREFIX + "web"
    spec = api_spec(args.cpu, args.memory, replicas=args.replicas)
    create_app(name, project, "api", spec)
    result = deploy_and_wait(name, API_IMAGE, spec=spec)
    print(f"{name}: {result['status']} replicas {args.replicas} cpu {args.cpu} memory {args.memory} "
          f"→ http://{name}.apps.localhost:18080/  {result['error'] or ''}")
    return result


# ── C. 部署速度 ──────────────────────────────────────────────────────────


def cmd_deploys(args) -> list[dict]:
    project = PREFIX + "deploys"
    ensure_project(project)
    names = [f"{PREFIX}p{i:02d}" for i in range(args.count)]
    for name in names:
        create_app(name, project, "api", api_spec("200m", "128Mi"))
    started = time.time()
    with ThreadPoolExecutor(len(names)) as pool:
        results = list(pool.map(lambda n: deploy_and_wait(n, args.image or API_IMAGE), names))
    wall = time.time() - started
    for r in sorted(results, key=lambda r: r["total"]):
        print(f"{r['app']}  {r['status']:9}  queue {fmt(r['queue'])}  rollout {fmt(r['run'])}  "
              f"total {fmt(r['total'])}  {r['error'] or ''}")
    totals = [r["total"] for r in results]
    print(f"{args.count} deploys at once: all done in {wall:.1f}s; total p50 {fmt(pct(totals, 50))} "
          f"p95 {fmt(pct(totals, 95))}; queue max {fmt(max((r['queue'] or 0) for r in results))}; "
          f"failed {sum(r['status'] != 'SUCCEEDED' for r in results)}")
    return results


# ── D. 排程工作尖峰 ──────────────────────────────────────────────────────


def cmd_jobs(args) -> list[dict]:
    project = PREFIX + "jobs"
    ensure_project(project)
    names = [f"{PREFIX}j{i:02d}" for i in range(args.count)]
    spec = {"env": {"ROWS": str(args.rows), "SLEEP": str(args.sleep)},
            "resources": {"cpu": "100m", "memory": "64Mi"}}
    for name in names:
        create_app(name, project, "cronjob", spec)
    with ThreadPoolExecutor(len(names)) as pool:
        deployed = list(pool.map(lambda n: deploy_and_wait(n, JOB_IMAGE), names))
    bad = [d for d in deployed if d["status"] != "SUCCEEDED"]
    if bad:
        print(f"{len(bad)} cronjobs did not deploy: {bad[:3]}")
    fired = time.time()

    def run(name: str) -> dict:
        asked = time.time()
        rid = call("POST", f"/applications/{name}/runs")["run_id"]
        while time.time() - asked < 900:
            r = call("GET", f"/applications/{name}/runs/{rid}")
            if r["status"] in ("SUCCEEDED", "FAILED"):
                created, began, done = ts(r["created_at"]), ts(r.get("started_at")), ts(r.get("finished_at"))
                return {"app": name, "status": r["status"], "reason": r.get("reason"),
                        "to_start": (began - created) if began else None,
                        "total": (done - created) if done else time.time() - asked}
            time.sleep(1)
        return {"app": name, "status": "TIMEOUT", "reason": None, "to_start": None, "total": time.time() - asked}

    with ThreadPoolExecutor(len(names)) as pool:
        results = list(pool.map(run, names))
    wall = time.time() - fired
    starts = [r["to_start"] for r in results if r["to_start"] is not None]
    totals = [r["total"] for r in results]
    failed = [r for r in results if r["status"] != "SUCCEEDED"]
    print(f"{args.count} runs at once: all done in {wall:.1f}s; to start p50 {fmt(pct(starts, 50))} "
          f"max {fmt(max(starts) if starts else None)}; total p50 {fmt(pct(totals, 50))} max {fmt(max(totals))}; "
          f"failed {len(failed)} {[(r['app'], r['reason']) for r in failed][:5]}")
    return results


# ── E. 平台的查詢 API（狀態、log、用量都要請 worker 去讀 k3s）─────────────


def cmd_inspect(args) -> dict:
    project = PREFIX + "inspect"
    ensure_project(project)
    target = PREFIX + "watched"
    create_app(target, project, "api", api_spec("200m", "128Mi"))
    if call("GET", f"/applications/{target}").get("live_revision") is None:
        deploy_and_wait(target, API_IMAGE)
    paths = [f"/applications/{target}/status", f"/applications/{target}/logs?tail=50",
             f"/applications/{target}/metrics"]
    samples: dict[str, list[float]] = {p.split("/")[-1].split("?")[0]: [] for p in paths}
    errors: dict[str, int] = {}
    stop = time.time() + args.seconds

    def user(i: int) -> None:
        n = i
        while time.time() < stop:
            path = paths[n % len(paths)]
            n += 1
            start = time.time()
            try:
                response = http().get(BASE + "/v1" + path, timeout=30)
                key = path.split("/")[-1].split("?")[0]
                if response.status_code == 200:
                    samples[key].append(time.time() - start)
                else:
                    errors[str(response.status_code)] = errors.get(str(response.status_code), 0) + 1
            except requests.RequestException as exc:
                errors[type(exc).__name__] = errors.get(type(exc).__name__, 0) + 1
            time.sleep(args.think)

    deploy_results: list[dict] = []

    def deployer() -> None:
        # 同時有人在部署：部署要等多久（和沒人在看時比）。
        names = [f"{PREFIX}wd{i}" for i in range(args.with_deploys)]
        for name in names:
            create_app(name, project, "api", api_spec("200m", "128Mi"))
        with ThreadPoolExecutor(max(1, len(names))) as pool:
            deploy_results.extend(pool.map(lambda n: deploy_and_wait(n, API_IMAGE), names))

    threads = [threading.Thread(target=user, args=(i,)) for i in range(args.users)]
    if args.with_deploys:
        threads.append(threading.Thread(target=deployer))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = sum(len(v) for v in samples.values())
    print(f"{args.users} viewers for {args.seconds}s: {total} answers ({total / args.seconds:.1f}/s), errors {errors}")
    for key, values in samples.items():
        print(f"  {key:8} n={len(values):4d}  p50 {fmt(pct(values, 50), 'ms', 0) if not values else fmt(pct(values, 50) * 1000, 'ms', 0)}"
              f"  p95 {fmt(pct(values, 95) * 1000 if values else None, 'ms', 0)}"
              f"  max {fmt(max(values) * 1000 if values else None, 'ms', 0)}")
    for r in deploy_results:
        print(f"  deploy {r['app']}: {r['status']} queue {fmt(r['queue'])} rollout {fmt(r['run'])} total {fmt(r['total'])}")
    return {"samples": {k: {"n": len(v), "p50": pct(v, 50), "p95": pct(v, 95)} for k, v in samples.items()},
            "errors": errors, "deploys": deploy_results}


# ── 收尾 ─────────────────────────────────────────────────────────────────


def cmd_cleanup(args) -> None:
    apps = []
    cursor = None
    while True:
        page = call("GET", "/applications?limit=100" + (f"&cursor={cursor}" if cursor else ""))
        apps += [a["name"] for a in page["items"] if a["name"].startswith(PREFIX)]
        cursor = page.get("next_cursor")
        if not cursor:
            break
    with ThreadPoolExecutor(10) as pool:
        list(pool.map(lambda n: call("DELETE", f"/applications/{n}", ok=(202, 204, 404, 409)), apps))
    print(f"deleting {len(apps)} applications…", flush=True)
    deadline = time.time() + 900
    while time.time() < deadline:
        left = [a for a in call("GET", "/applications?limit=100")["items"] if a["name"].startswith(PREFIX)]
        if not left:
            break
        time.sleep(3)
    for project in call("GET", "/projects")["items"]:
        if project["name"].startswith(PREFIX):
            call("DELETE", f"/projects/{project['name']}", ok=(204, 404, 409))
    print("cleanup done")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", metavar="FILE", help="also write the results as JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("density", help="A: add small apps until the node is full")
    p.add_argument("--batch", type=int, default=5)
    p.add_argument("--max", type=int, default=120)
    p.add_argument("--cpu", default="100m")
    p.add_argument("--memory", default="96Mi")
    p.add_argument("--stop-on-failure", action="store_true")
    p = sub.add_parser("target", help="B: deploy cap-web with N replicas for apps_locustfile.py")
    p.add_argument("--replicas", type=int, default=1)
    p.add_argument("--cpu", default="500m")
    p.add_argument("--memory", default="128Mi")
    p = sub.add_parser("deploys", help="C: N deploys at the same time")
    p.add_argument("--count", type=int, default=10)
    p.add_argument("--image")
    p = sub.add_parser("jobs", help="D: N scheduled jobs run at the same time")
    p.add_argument("--count", type=int, default=20)
    p.add_argument("--rows", type=int, default=5)
    p.add_argument("--sleep", type=float, default=1)
    p = sub.add_parser("inspect", help="E: many people looking at status / logs / metrics")
    p.add_argument("--users", type=int, default=20)
    p.add_argument("--seconds", type=int, default=60)
    p.add_argument("--think", type=float, default=0.5, help="seconds between one viewer's requests")
    p.add_argument("--with-deploys", type=int, default=0)
    sub.add_parser("cleanup", help="delete every cap-* application and project")
    args = parser.parse_args()
    if not TOKEN:
        print("set ZENTRA_TOKEN to the admin token", file=sys.stderr)
        return 2
    result = {"density": cmd_density, "target": cmd_target, "deploys": cmd_deploys, "jobs": cmd_jobs, "inspect": cmd_inspect,
              "cleanup": cmd_cleanup}[args.cmd](args)
    if args.json and result is not None:
        with open(args.json, "w") as fh:
            json.dump(result, fh, indent=2, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
