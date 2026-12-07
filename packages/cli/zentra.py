#!/usr/bin/env python3
"""zentra —— 從終端機或 CI 管理 Zentra Application（specs/application.md〈CLI〉）。

只用 Python 標準函式庫（3.9+），一個檔案：`pipx install ./packages/cli` 裝成 `zentra` 指令，
或直接把這個檔案複製進自己的 repo，`python3 zentra.py …`。走的是平台的 REST API（`/v1`），
規則和 Console、MCP 是同一套。

登入資料的來源（前面的優先）：
  網址：--url → ZENTRA_URL → `zentra login` 存的設定檔
  token：ZENTRA_TOKEN → ZENTRA_ADMIN_TOKEN → 設定檔（只在網址和設定檔相同時才用，不會把 token 送去別的平台）
token 不接受指令參數（會留在 shell 歷史與 CI log 裡）。

結束代碼：0 成功 · 1 失敗（平台拒絕、部署 / 執行失敗、等太久）· 2 指令用錯 · 130 按了 Ctrl-C。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, NoReturn

__version__ = "0.1.0"

APP_TYPES = ("api", "mcp", "agent", "cronjob", "worker")
DEPLOY_DONE = ("SUCCEEDED", "FAILED", "SUPERSEDED")
RUN_DONE = ("SUCCEEDED", "FAILED")
POLL_SECONDS = 3
HTTP_TIMEOUT = 60


# ── 輸出 ────────────────────────────────────────────────────────────────


class CliError(Exception):
    """印到 stderr、exit 1。"""


def _in_github_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def fail(message: str) -> NoReturn:
    raise CliError(message)


def info(message: str) -> None:
    sys.stdout.flush()  # CI 把 stdout 接到管線時會緩衝；先清掉，log 和錯誤才會照順序出現。
    print(message, file=sys.stderr, flush=True)


def error_line(message: str) -> None:
    # GitHub Actions 會把 ::error:: 開頭的行標成紅色註記。
    prefix = "::error::" if _in_github_actions() else "error: "
    sys.stdout.flush()
    print(prefix + message, file=sys.stderr, flush=True)


def print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def table(rows: list[list[Any]], headers: list[str]) -> None:
    cells = [[_cell(v) for v in row] for row in rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(headers)]
    print("  ".join(h.upper().ljust(w) for h, w in zip(headers, widths)).rstrip())
    for row in cells:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip())


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def when(value: str | None) -> str:
    """ISO 時間 → `2026-12-07 14:03:11`（UTC，和平台一致）。"""
    if not value:
        return "-"
    return value.replace("T", " ")[:19]


def short_image(ref: str | None) -> str:
    if not ref:
        return "-"
    if "@sha256:" in ref:
        name, digest = ref.split("@sha256:", 1)
        return f"{name}@sha256:{digest[:12]}"
    return ref


# ── 設定 ────────────────────────────────────────────────────────────────


def config_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "zentra", "config.json")


def load_config() -> dict[str, Any]:
    try:
        with open(config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        fail(f"cannot read {config_path()}: {exc}")
    return data if isinstance(data, dict) else {}


def save_config(data: dict[str, Any]) -> None:
    path = config_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    # 先以 0600 建檔再寫：token 不會有一瞬間是別人可讀的。
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.chmod(path, 0o600)


def normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        fail(f"not a platform URL: {url!r} (expected e.g. https://zentra.example.com)")
    return url


class Client:
    def __init__(self, url: str, token: str | None):
        self.url = url
        self.token = token
        host = urllib.parse.urlparse(url).hostname or ""
        if token and url.startswith("http://") and host not in ("localhost", "127.0.0.1", "::1"):
            info(f"warning: {url} is plain http; the token is sent unencrypted")

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "Client":
        config = load_config()
        raw = getattr(args, "url", None) or os.environ.get("ZENTRA_URL") or config.get("url")
        if not raw:
            fail("no platform URL: run `zentra login`, or set ZENTRA_URL")
        url = normalize_url(raw)
        token = os.environ.get("ZENTRA_TOKEN") or os.environ.get("ZENTRA_ADMIN_TOKEN")
        if not token and config.get("url") and normalize_url(config["url"]) == url:
            token = config.get("token")
        return cls(url, token or None)

    def request(self, method: str, path: str, body: Any = None, *, query: dict[str, Any] | None = None,
                headers: dict[str, str] | None = None) -> Any:
        url = self.url + "/v1" + path
        if query:
            clean = {k: v for k, v in query.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        data = None
        req_headers = {"Accept": "application/json", "User-Agent": f"zentra-cli/{__version__}"}
        if body is not None:
            data = json.dumps(body).encode()
            req_headers["Content-Type"] = "application/json"
        if self.token:
            req_headers["Authorization"] = f"Bearer {self.token}"
        req_headers.update(headers or {})
        req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise ApiError.from_http(exc) from None
        except urllib.error.URLError as exc:
            fail(f"cannot reach {self.url}: {exc.reason}")
        except (TimeoutError, socket.timeout):
            fail(f"{self.url} did not answer within {HTTP_TIMEOUT}s")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            fail(f"{self.url} did not answer with JSON; is this a Zentra platform?")


class ApiError(CliError):
    def __init__(self, status: int, code: str, message: str, details: Any):
        self.status, self.code, self.message, self.details = status, code, message, details
        text = f"{code}: {message}"
        if details:
            text += "\n" + json.dumps(details, indent=2, ensure_ascii=False)
        super().__init__(text)

    @classmethod
    def from_http(cls, exc: urllib.error.HTTPError) -> "ApiError":
        raw = exc.read()
        try:
            err = json.loads(raw)["error"]
            return cls(exc.code, err.get("code", "ERROR"), err.get("message", ""), err.get("details"))
        except (ValueError, KeyError, TypeError):
            pass
        if exc.code == 401:
            return cls(401, "UNAUTHORIZED", "the platform needs a token: run `zentra login`, or set ZENTRA_TOKEN", None)
        text = raw.decode(errors="replace").strip()[:300]
        return cls(exc.code, f"HTTP_{exc.code}", text or exc.reason, None)


def app_path(app: str, *rest: str) -> str:
    parts = [urllib.parse.quote(app, safe="")] + [urllib.parse.quote(p, safe="") for p in rest]
    return "/applications/" + "/".join(parts)


def read_spec(path: str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        text = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    except OSError as exc:
        fail(f"cannot read spec {path}: {exc}")
    try:
        spec = json.loads(text)
    except ValueError as exc:
        fail(f"spec {path} is not valid JSON: {exc}")
    if not isinstance(spec, dict):
        fail(f"spec {path} must be a JSON object")
    return spec


# ── 等結果 ──────────────────────────────────────────────────────────────


def wait_deployment(client: Client, deployment: dict[str, Any], timeout: int, as_json: bool) -> int:
    dep_id = deployment["deployment_id"]
    status = deployment["status"]
    deadline = time.monotonic() + timeout
    info(f"deployment {dep_id}: {status}")
    try:
        while status not in DEPLOY_DONE:
            if time.monotonic() >= deadline:
                error_line(f"still {status} after {timeout}s; the platform keeps going. "
                           f"Check later with: zentra deployment {dep_id}")
                return 1
            time.sleep(POLL_SECONDS)
            deployment = client.request("GET", f"/deployments/{urllib.parse.quote(dep_id, safe='')}")
            if deployment["status"] != status:
                status = deployment["status"]
                info(f"deployment {dep_id}: {status}")
    except KeyboardInterrupt:
        info(f"\nstopped waiting; the deployment continues. Check with: zentra deployment {dep_id}")
        return 130
    return report_deployment(client, deployment, as_json)


def report_deployment(client: Client, deployment: dict[str, Any], as_json: bool) -> int:
    status = deployment["status"]
    if as_json:
        print_json(deployment)
    if status == "SUCCEEDED":
        if not as_json:
            app = client.request("GET", app_path(deployment["application_name"]))
            print(f"deployed {deployment['application_name']} revision {deployment['revision']}"
                  f" ({short_image(deployment['image_ref'])})")
            if app.get("endpoint"):
                print(f"url: {app['endpoint']}")
        return 0
    if status == "SUPERSEDED":
        info("a newer deployment replaced this one before it started; nothing to do")
        return 0
    if status == "FAILED":
        print_failure(deployment)
        return 1
    return 0


def print_failure(deployment: dict[str, Any]) -> None:
    error = deployment.get("error") or {}
    details = error.get("details") or {}
    stage = details.get("stage") or "?"
    error_line(f"deployment failed at stage {stage}: {error.get('message', '')}")
    previous = deployment.get("previous_revision")
    info(f"the live version is unchanged (revision {previous})" if previous
         else "nothing was live before; nothing is running now")
    for pod in details.get("pods") or []:
        state = pod.get("waiting") or pod.get("phase") or "?"
        last = pod.get("last_exit") or {}
        extra = f" last_exit={last.get('reason')}({last.get('code')})" if last else ""
        info(f"--- {pod.get('pod')} {state} restarts={pod.get('restarts')}{extra}")
        if pod.get("log_tail"):
            info(pod["log_tail"].rstrip())
    mcp = details.get("mcp")
    if mcp:
        info("--- MCP check\n" + json.dumps(mcp, indent=2, ensure_ascii=False))


def wait_run(client: Client, app: str, run: dict[str, Any], timeout: int, as_json: bool) -> int:
    run_id = run["run_id"]
    status = run["status"]
    deadline = time.monotonic() + timeout
    info(f"run {run_id}: {status}")
    try:
        while status not in RUN_DONE:
            if time.monotonic() >= deadline:
                error_line(f"still {status} after {timeout}s; the run keeps going. "
                           f"Check later with: zentra apps runs {app} {run_id}")
                return 1
            time.sleep(POLL_SECONDS)
            run = client.request("GET", app_path(app, "runs", run_id))
            if run["status"] != status:
                status = run["status"]
                info(f"run {run_id}: {status}")
    except KeyboardInterrupt:
        info(f"\nstopped waiting; the run continues. Check with: zentra apps runs {app} {run_id}")
        return 130
    run = client.request("GET", app_path(app, "runs", run_id))  # 含 log
    if as_json:
        print_json(run)
    else:
        show_run(run)
    if run["status"] == "FAILED":
        error_line(f"run failed: {run.get('reason') or ''} {run.get('message') or ''}".strip())
        return 1
    return 0


def show_run(run: dict[str, Any]) -> None:
    print(f"run {run['run_id']}  {run['status']}  revision {_cell(run.get('revision'))}  "
          f"trigger {run['trigger']}  exit_code {_cell(run.get('exit_code'))}")
    print(f"started {when(run.get('started_at'))}  finished {when(run.get('finished_at'))}")
    if run.get("reason") or run.get("message"):
        print(f"reason: {_cell(run.get('reason'))} {run.get('message') or ''}".rstrip())
    if run.get("log_tail") is not None:
        note = " (last 64 KB)" if run.get("log_truncated") else ""
        print(f"--- log{note}")
        print(run["log_tail"].rstrip())


# ── 指令 ────────────────────────────────────────────────────────────────


def cmd_login(args: argparse.Namespace) -> int:
    raw = args.url or os.environ.get("ZENTRA_URL") or load_config().get("url")
    if not raw:
        if not sys.stdin.isatty():
            fail("give --url")
        raw = input("Platform URL (e.g. https://zentra.example.com): ")
    url = normalize_url(raw)
    if sys.stdin.isatty():
        token = getpass.getpass("Admin token (empty if the platform has none): ").strip()
    else:
        token = sys.stdin.readline().strip()
    client = Client(url, token or None)
    try:
        client.request("GET", "/applications", query={"limit": 1})
    except ApiError as exc:
        if exc.status == 401:
            fail("the platform did not accept this token; nothing saved")
        raise
    save_config({"url": url, "token": token or None})
    print(f"logged in to {url}; saved to {config_path()}")
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    try:
        os.remove(config_path())
        print(f"removed {config_path()}")
    except FileNotFoundError:
        print("not logged in")
    return 0


def cmd_apps_list(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", "/applications", query={"limit": args.limit, "project": args.project})
    if args.json:
        print_json(data)
        return 0
    rows = []
    for app in data["items"]:
        latest = app.get("latest_deployment") or {}
        live = app.get("live_revision") or {}
        where = app.get("endpoint") or ("(deleting)" if app.get("deleting") else "-")
        rows.append([app["name"], app["type"], app.get("project", "default"), live.get("revision"),
                     latest.get("status"), where])
    table(rows, ["name", "type", "project", "live", "last deploy", "url"])
    if data.get("next_cursor"):
        info(f"(more than {args.limit}; use --limit)")
    return 0


def cmd_apps_get(client: Client, args: argparse.Namespace) -> int:
    app = client.request("GET", app_path(args.app))
    if args.json:
        print_json(app)
        return 0
    live = app.get("live_revision")
    latest = app.get("latest_deployment")
    print(f"name:        {app['name']} ({app['type']})")
    print(f"project:     {app.get('project', 'default')}")
    if app.get("description"):
        print(f"description: {app['description']}")
    print(f"url:         {app.get('endpoint') or '-'}")
    if app.get("internal_url"):
        callers = ((live or {}).get("spec") or {}).get("callers") or []
        who = ("whole project" if "*" in callers else ", ".join(callers)) if callers else "nobody (spec.callers)"
        print(f"internal:    {app['internal_url']}  callable by {who}")
    print(f"live:        " + (f"revision {live['revision']}  {short_image(live['image_ref'])}" if live else "-"))
    if latest:
        print(f"last deploy: {latest['status']}  revision {latest['revision']}  {when(latest['created_at'])}"
              f"  by {latest['actor']}")
        if latest.get("error"):
            print(f"             {latest['error'].get('message')}")
    schedule = app.get("schedule")
    if schedule:
        state = "paused" if schedule.get("paused") else f"next {when(schedule.get('next_run_at'))}"
        print(f"schedule:    {schedule.get('schedule') or 'manual only'} ({schedule.get('timezone') or 'UTC'}), {state}")
    volume = app.get("volume")
    if volume:
        used = volume.get("used_bytes")
        usage = "not measured yet" if used is None else (
            (f"{used / 2**30:.2f}Gi" if used >= 2**30 else f"{used / 2**20:.1f}Mi")
            + f" used at {when(volume.get('measured_at'))}"
            + ("  OVER THE SIZE: delete data or grow it" if volume.get("over") else ""))
        print(f"volume:      {volume['size']} at {volume.get('mount_path', '/data')}, {usage}")
    if app.get("deleting"):
        print("deleting:    yes")
    request = app.get("delete_request")
    if request:
        print(f"delete request from {request['requested_by']}, waiting for approval in the Console "
              f"until {when(request['expires_at'])}: {request.get('reason') or ''}")
    print("spec (used by the next deploy):")
    print(json.dumps(app.get("spec") or {}, indent=2, ensure_ascii=False))
    return 0


def cmd_apps_create(client: Client, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {"name": args.name, "type": args.type}
    if args.project:
        body["project"] = args.project
    if args.description is not None:
        body["description"] = args.description
    spec = read_spec(args.spec)
    if spec is not None:
        body["spec"] = spec
    app = client.request("POST", "/applications", body)
    if args.json:
        print_json(app)
    else:
        print(f"created {app['name']} ({app['type']}, project {app.get('project', 'default')}); deploy it with: zentra deploy {app['name']} <image>")
    return 0


def cmd_apps_update(client: Client, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {}
    if args.description is not None:
        body["description"] = args.description
    spec = read_spec(args.spec)
    if spec is not None:
        body["spec"] = spec
    if not body:
        fail("nothing to change: give --description and/or --spec")
    app = client.request("PATCH", app_path(args.app), body)
    if args.json:
        print_json(app)
    else:
        print(f"updated {app['name']}; the next deploy uses the new spec (nothing was redeployed)")
    return 0


def cmd_apps_delete(client: Client, args: argparse.Namespace) -> int:
    if not args.yes:
        if not sys.stdin.isatty():
            fail("deleting needs confirmation; pass --yes when there is no terminal")
        info(f"This removes {args.app} from k3s together with its versions, deployments, runs and secrets."
             " It cannot be undone.")
        typed = input(f"Type the name ({args.app}) to confirm: ").strip()
        if typed != args.app:
            fail("name did not match; nothing deleted")
    app = client.request("DELETE", app_path(args.app))
    if args.json:
        print_json(app)
    else:
        print(f"deleting {app['name']}; the platform is removing its resources")
    return 0


def cmd_apps_status(client: Client, args: argparse.Namespace) -> int:
    status = client.request("GET", app_path(args.app, "status"))
    if args.json:
        print_json(status)
        return 0
    print(f"{status['application_name']}: live revision {_cell(status.get('live_revision'))}, "
          f"{status['ready_replicas']}/{status['replicas']} ready, {status['updated_replicas']} on the newest version")
    if status["pods"]:
        rows = []
        for pod in status["pods"]:
            last = pod.get("last_exit") or {}
            rows.append([pod["pod"], pod.get("revision"), pod.get("phase"), pod["ready"], pod["restarts"],
                         pod.get("waiting"), last.get("reason")])
        table(rows, ["pod", "rev", "phase", "ready", "restarts", "waiting", "last exit"])
    else:
        print("no pods")
    if status["events"]:
        print("recent warnings:")
        for event in status["events"]:
            print(f"  {when(event.get('last_seen'))}  {event.get('reason')}  x{event.get('count')}  "
                  f"{event.get('object')}: {event.get('message')}")
    return 0


_UNAVAILABLE = {
    "NOT_CONFIGURED": "monitoring is not connected (PROMETHEUS_URL)",
    "UNREACHABLE": "monitoring did not answer",
    "NO_INGRESS": "no traffic through the ingress for this type / expose",
    "METRICS_UNAVAILABLE": "the cluster has no metrics-server",
    "WORKER_TIMEOUT": "the worker did not answer in time",
}


def _num(value: Any, unit: str = "") -> str:
    return "-" if value is None else f"{value:g}{unit}"


def cmd_apps_metrics(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", app_path(args.app, "metrics"))
    if args.json:
        print_json(data)
        return 0
    if data["pods"]:
        rows = [[pod["pod"], pod.get("revision"),
                 f"{_num(pod.get('cpu_millicores'), 'm')} / {_num(pod.get('cpu_limit_millicores'), 'm')}",
                 _num(pod.get("cpu_percent"), "%"),
                 f"{_num(pod.get('memory_mib'), 'Mi')} / {_num(pod.get('memory_limit_mib'), 'Mi')}",
                 _num(pod.get("memory_percent"), "%")] for pod in data["pods"]]
        table(rows, ["pod", "rev", "cpu", "cpu %", "memory", "memory %"])
    else:
        reason = data.get("usage_unavailable")
        print("no pods" + (f" ({_UNAVAILABLE.get(reason, reason)})" if reason else ""))
    traffic = data.get("traffic")
    if traffic is None:
        reason = data.get("traffic_unavailable")
        print(f"traffic: {_UNAVAILABLE.get(reason, reason)}")
        return 0
    ratio = traffic.get("error_ratio")
    print(f"last {traffic['window_seconds'] // 60} min through the ingress: {traffic['requests']} requests, "
          f"{traffic['errors_5xx']} 5xx ({'-' if ratio is None else f'{ratio:.1%}'}), "
          f"p95 {_num(traffic.get('p95_ms'), ' ms')}")
    return 0


def cmd_apps_logs(client: Client, args: argparse.Namespace) -> int:
    query = {"tail": args.tail, "previous": "true" if args.previous else None,
             "since_seconds": args.since, "pod": args.pod}
    data = client.request("GET", app_path(args.app, "logs"), query=query)
    if args.json:
        print_json(data)
        return 0
    if not data["pods"]:
        info("no pods")
    for pod in data["pods"]:
        which = " (previous container)" if pod.get("previous") else ""
        print(f"==> {pod['pod']} revision {_cell(pod.get('revision'))}{which}")
        if pod.get("error"):
            print(f"(no log: {pod['error']})")
        if pod.get("truncated"):
            print("(older lines cut)")
        if pod.get("text"):
            print(pod["text"].rstrip())
    return 0


def cmd_apps_deployments(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", app_path(args.app, "deployments"), query={"limit": args.limit})
    if args.json:
        print_json(data)
        return 0
    rows = [[d["deployment_id"], d["revision"], d["status"], ((d.get("error") or {}).get("details") or {}).get("stage"),
             d["actor"], when(d["created_at"]), short_image(d.get("requested_image") or d["image_ref"])]
            for d in data["items"]]
    table(rows, ["deployment", "rev", "status", "failed at", "by", "created", "image"])
    return 0


def cmd_apps_revisions(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", app_path(args.app, "revisions"), query={"limit": args.limit})
    if args.json:
        print_json(data)
        return 0
    live = (client.request("GET", app_path(args.app)).get("live_revision") or {}).get("revision")
    rows = [[r["revision"], "live" if r["revision"] == live else "", when(r["created_at"]),
             short_image(r["image_ref"])] for r in data["items"]]
    table(rows, ["rev", "", "created", "image"])
    return 0


def cmd_apps_runs(client: Client, args: argparse.Namespace) -> int:
    if args.run_id:
        run = client.request("GET", app_path(args.app, "runs", args.run_id))
        if args.json:
            print_json(run)
        else:
            show_run(run)
        return 0
    data = client.request("GET", app_path(args.app, "runs"), query={"limit": args.limit})
    if args.json:
        print_json(data)
        return 0
    rows = [[r["run_id"], r["status"], r["trigger"], r.get("revision"), r.get("exit_code"), r.get("reason"),
             when(r.get("started_at") or r["created_at"])] for r in data["items"]]
    table(rows, ["run", "status", "trigger", "rev", "exit", "reason", "started"])
    return 0


def _idempotency(args: argparse.Namespace) -> dict[str, str]:
    return {"Idempotency-Key": args.idempotency_key} if args.idempotency_key else {}


def cmd_deploy(client: Client, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {"image_ref": args.image}
    spec = read_spec(args.spec)
    if spec is not None:
        body["spec"] = spec
    deployment = client.request("POST", app_path(args.app, "deployments"), body, headers=_idempotency(args))
    info(f"revision {deployment['revision']}: {short_image(deployment['image_ref'])}")
    if args.no_wait:
        print_json(deployment) if args.json else print(deployment["deployment_id"])
        return 0
    return wait_deployment(client, deployment, args.timeout, args.json)


def cmd_rollback(client: Client, args: argparse.Namespace) -> int:
    body = {"revision": args.revision} if args.revision else {}
    deployment = client.request("POST", app_path(args.app, "rollback"), body, headers=_idempotency(args))
    info(f"rolling back to revision {deployment['revision']}: {short_image(deployment['image_ref'])}")
    if args.no_wait:
        print_json(deployment) if args.json else print(deployment["deployment_id"])
        return 0
    return wait_deployment(client, deployment, args.timeout, args.json)


def cmd_deployment(client: Client, args: argparse.Namespace) -> int:
    deployment = client.request("GET", f"/deployments/{urllib.parse.quote(args.deployment_id, safe='')}")
    if args.wait:
        return wait_deployment(client, deployment, args.timeout, args.json)
    if args.json:
        print_json(deployment)
    else:
        print(f"{deployment['application_name']} revision {deployment['revision']}: {deployment['status']}"
              f"  by {deployment['actor']}  {when(deployment['created_at'])}")
        print(f"image: {deployment['image_ref']}")
        if deployment["status"] == "FAILED":
            print_failure(deployment)
    return 1 if deployment["status"] == "FAILED" else 0


def cmd_run(client: Client, args: argparse.Namespace) -> int:
    path = app_path(args.app, "runs", args.rerun, "rerun") if args.rerun else app_path(args.app, "runs")
    run = client.request("POST", path, {}, headers=_idempotency(args))
    if args.no_wait:
        print_json(run) if args.json else print(run["run_id"])
        return 0
    return wait_run(client, args.app, run, args.timeout, args.json)


def cmd_pause(client: Client, args: argparse.Namespace) -> int:
    app = client.request("POST", app_path(args.app, "pause"))
    print_json(app) if args.json else print(f"{app['name']}: schedule paused (manual runs still work)")
    return 0


def cmd_resume(client: Client, args: argparse.Namespace) -> int:
    app = client.request("POST", app_path(args.app, "resume"))
    if args.json:
        print_json(app)
    else:
        nxt = (app.get("schedule") or {}).get("next_run_at")
        print(f"{app['name']}: schedule resumed" + (f", next run {when(nxt)}" if nxt else ""))
    return 0


def cmd_secrets_list(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", app_path(args.app, "secrets"))
    if args.json:
        print_json(data)
        return 0
    rows = [[s["name"], ", ".join(s["used_by"]) or "-", when(s["updated_at"])] for s in data["items"]]
    table(rows, ["name", "used by env", "updated"])
    return 0


def _secret_value(args: argparse.Namespace) -> str:
    if args.from_file:
        try:
            if args.from_file == "-":
                value = sys.stdin.read()
            else:
                with open(args.from_file, encoding="utf-8") as fh:
                    value = fh.read()
        except OSError as exc:
            fail(f"cannot read {args.from_file}: {exc}")
        # 檔案結尾常有一個換行，那不是值的一部分。
        return value[:-1] if value.endswith("\n") else value
    if sys.stdin.isatty():
        value = getpass.getpass(f"Value for {args.name}: ")
        if getpass.getpass("Again: ") != value:
            fail("the two values differ; nothing saved")
        return value
    value = sys.stdin.read()
    return value[:-1] if value.endswith("\n") else value


def cmd_secrets_set(client: Client, args: argparse.Namespace) -> int:
    value = _secret_value(args)
    if not value:
        fail("empty value; nothing saved")
    data = client.request("PUT", app_path(args.app, "secrets", args.name), {"value": value})
    if args.json:
        print_json(data)
    else:
        print(f"saved {args.name}; it takes effect on the next deploy "
              f"(redeploy the same image to apply it now)")
    return 0


def cmd_secrets_unset(client: Client, args: argparse.Namespace) -> int:
    client.request("DELETE", app_path(args.app, "secrets", args.name))
    print(f"deleted {args.name}")
    return 0


def cmd_tokens_list(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", "/access-tokens")
    if args.json:
        print_json(data)
        return 0
    rows = [[t["token_id"], t["name"], t["role"], _token_scope(t),
             t["state"], when(t.get("expires_at")), when(t.get("last_used_at")), t["token_prefix"] + "…"]
            for t in data["items"]]
    table(rows, ["id", "name", "role", "can touch", "state", "expires", "last used", "token"])
    return 0


def _token_scope(token: dict[str, Any]) -> str:
    if token.get("projects"):
        return "projects " + ", ".join(token["projects"])
    if token.get("applications"):
        return ", ".join(token["applications"])
    return "all"


def cmd_tokens_create(client: Client, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {"name": args.name, "role": args.role}
    if args.app:
        body["applications"] = args.app
    if args.project:
        body["projects"] = args.project
    if args.expires_days:
        body["expires_in_days"] = args.expires_days
    data = client.request("POST", "/access-tokens", body)
    if args.json:
        print_json(data)
        return 0
    scope = _token_scope(data)
    scope = "all applications" if scope == "all" else scope
    info(f"created {data['name']} ({data['role']}, {scope}"
         + (f", expires {when(data['expires_at'])}" if data.get("expires_at") else ", never expires") + ")")
    info("This is the only time the token is shown; store it now (e.g. as a CI secret):")
    print(data["token"])
    return 0


def cmd_tokens_revoke(client: Client, args: argparse.Namespace) -> int:
    data = client.request("DELETE", f"/access-tokens/{urllib.parse.quote(args.token_id, safe='')}")
    print_json(data) if args.json else print(f"revoked {data['name']}; it stops working right away")
    return 0


def _quota(args: argparse.Namespace) -> dict[str, Any] | None:
    """--cpu / --memory / --max-apps / --storage；`none` = 不限。都沒給 = None（建立時用預設、修改時不動）。"""
    given = {"cpu": args.cpu, "memory": args.memory, "applications": args.max_apps, "storage": args.storage}
    if all(value is None for value in given.values()):
        return None
    return {key: (None if value == "none" else (int(value) if key == "applications" else value))
            for key, value in given.items() if value is not None}


def _show_project(project: dict[str, Any]) -> None:
    quota, usage = project["quota"], project["usage"]
    limit = lambda value: "unlimited" if value is None else value  # noqa: E731
    print(f"name:         {project['name']}")
    if project.get("description"):
        print(f"description:  {project['description']}")
    print(f"namespace:    {project['namespace']}")
    print(f"cpu:          {usage['cpu']} of {limit(quota['cpu'])}")
    print(f"memory:       {usage['memory']} of {limit(quota['memory'])}")
    print(f"applications: {usage['applications']} of {limit(quota['applications'])}")
    print(f"storage:      {usage.get('storage', '0')} of {limit(quota.get('storage'))}")


def cmd_projects_list(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", "/projects")
    if args.json:
        print_json(data)
        return 0
    limit = lambda value: "-" if value is None else value  # noqa: E731
    rows = [[p["name"], f"{p['usage']['cpu']} / {limit(p['quota']['cpu'])}",
             f"{p['usage']['memory']} / {limit(p['quota']['memory'])}",
             f"{p['usage']['applications']} / {limit(p['quota']['applications'])}",
             f"{p['usage'].get('storage', '0')} / {limit(p['quota'].get('storage'))}", p.get("description")]
            for p in data["items"]]
    table(rows, ["name", "cpu used / max", "memory used / max", "apps / max", "storage / max", "description"])
    return 0


def cmd_projects_get(client: Client, args: argparse.Namespace) -> int:
    data = client.request("GET", f"/projects/{urllib.parse.quote(args.project, safe='')}")
    print_json(data) if args.json else _show_project(data)
    return 0


def cmd_projects_create(client: Client, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {"name": args.name}
    if args.description is not None:
        body["description"] = args.description
    quota = _quota(args)
    if quota is not None:
        # 沒給的欄位用平台預設（CPU 4、記憶體 8Gi、20 個、硬碟 20Gi）。
        body["quota"] = {"cpu": "4", "memory": "8Gi", "applications": 20, "storage": "20Gi", **quota}
    data = client.request("POST", "/projects", body)
    print_json(data) if args.json else _show_project(data)
    return 0


def cmd_projects_update(client: Client, args: argparse.Namespace) -> int:
    path = f"/projects/{urllib.parse.quote(args.project, safe='')}"
    body: dict[str, Any] = {}
    if args.description is not None:
        body["description"] = args.description or None
    quota = _quota(args)
    if quota is not None:
        current = client.request("GET", path)["quota"]
        body["quota"] = {**current, **quota}  # 上限整份取代：沒給的沿用現在的
    if not body:
        raise CliError("nothing to change: give --description, --cpu, --memory, --max-apps or --storage")
    data = client.request("PATCH", path, body)
    print_json(data) if args.json else _show_project(data)
    return 0


def cmd_projects_delete(client: Client, args: argparse.Namespace) -> int:
    if not args.yes:
        if not sys.stdin.isatty():
            raise CliError(f"refusing to delete project {args.project} without --yes")
        answer = input(f"Delete project {args.project} and its k3s namespace? Type its name to confirm: ")
        if answer.strip() != args.project:
            info("not deleted")
            return 1
    client.request("DELETE", f"/projects/{urllib.parse.quote(args.project, safe='')}")
    print(f"deleted project {args.project}")
    return 0


def cmd_audit(client: Client, args: argparse.Namespace) -> int:
    query = {"limit": args.limit, "application": args.app, "actor": args.actor, "outcome": args.outcome,
             "source": args.source}
    data = client.request("GET", "/audit", query=query)
    if args.json:
        print_json(data)
        return 0
    rows = [[when(e["created_at"]), e["actor"], e["action"], e.get("application_name"), e["outcome"],
             e.get("error_code") or (e.get("status_code") if e["source"] == "rest" else "")]
            for e in data["items"]]
    table(rows, ["time (utc)", "who", "action", "app", "result", "code"])
    if data.get("next_cursor"):
        info(f"(more than {args.limit}; use --limit)")
    return 0


# ── 參數 ────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", help="platform URL (default: ZENTRA_URL, then `zentra login`)")
    common.add_argument("--json", action="store_true", help="print the platform's JSON answer")

    wait = argparse.ArgumentParser(add_help=False)
    wait.add_argument("--no-wait", action="store_true", help="return right after the platform accepts it")
    wait.add_argument("--timeout", type=int, default=600, help="seconds to wait for a result (default 600)")
    wait.add_argument("--idempotency-key", help="same key + same request = the same deployment/run, not a new one")

    parser = argparse.ArgumentParser(
        prog="zentra", description="Manage Zentra applications from a terminal or CI.",
        epilog="Exit codes: 0 ok, 1 failed, 2 bad usage, 130 interrupted.")
    parser.add_argument("--version", action="version", version=f"zentra {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    p = sub.add_parser("login", help="save the platform URL and token")
    p.add_argument("--url", help="platform URL")
    p.set_defaults(handler=cmd_login, needs_client=False)
    p = sub.add_parser("logout", help="forget the saved URL and token")
    p.set_defaults(handler=cmd_logout, needs_client=False)

    apps = sub.add_parser("apps", help="list, inspect, create, change, delete applications")
    asub = apps.add_subparsers(dest="apps_command", metavar="ACTION", required=True)

    p = asub.add_parser("list", parents=[common], help="all applications")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--project", help="only this project")
    p.set_defaults(handler=cmd_apps_list)
    p = asub.add_parser("get", parents=[common], help="one application, with its spec")
    p.add_argument("app")
    p.set_defaults(handler=cmd_apps_get)
    p = asub.add_parser("create", parents=[common], help="create (does not deploy)")
    p.add_argument("name")
    p.add_argument("--type", required=True, choices=APP_TYPES)
    p.add_argument("--project", help="project to create it in (default: default); cannot change later")
    p.add_argument("--description")
    p.add_argument("--spec", metavar="FILE", help="spec as a JSON file (- = stdin)")
    p.set_defaults(handler=cmd_apps_create)
    p = asub.add_parser("update", parents=[common], help="change the description or the spec of the next deploy")
    p.add_argument("app")
    p.add_argument("--description")
    p.add_argument("--spec", metavar="FILE", help="the WHOLE spec as a JSON file (- = stdin)")
    p.set_defaults(handler=cmd_apps_update)
    p = asub.add_parser("delete", parents=[common], help="delete, with everything it owns")
    p.add_argument("app")
    p.add_argument("--yes", action="store_true", help="do not ask (needed without a terminal)")
    p.set_defaults(handler=cmd_apps_delete)
    p = asub.add_parser("status", parents=[common], help="what runs on k3s right now")
    p.add_argument("app")
    p.set_defaults(handler=cmd_apps_status)
    p = asub.add_parser("metrics", parents=[common],
                        help="CPU / memory now, and the last hour of requests, 5xx and latency")
    p.add_argument("app")
    p.set_defaults(handler=cmd_apps_metrics)
    p = asub.add_parser("logs", parents=[common], help="last log lines of each pod")
    p.add_argument("app")
    p.add_argument("--tail", type=int, default=100, help="lines per pod (max 2000)")
    p.add_argument("--previous", action="store_true", help="the container that crashed before")
    p.add_argument("--since", type=int, metavar="SECONDS")
    p.add_argument("--pod")
    p.set_defaults(handler=cmd_apps_logs)
    p = asub.add_parser("deployments", parents=[common], help="recent deployments")
    p.add_argument("app")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(handler=cmd_apps_deployments)
    p = asub.add_parser("revisions", parents=[common], help="versions you can roll back to")
    p.add_argument("app")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(handler=cmd_apps_revisions)
    p = asub.add_parser("runs", parents=[common], help="cronjob run history, or one run with its log")
    p.add_argument("app")
    p.add_argument("run_id", nargs="?")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(handler=cmd_apps_runs)

    p = sub.add_parser("deploy", parents=[common, wait], help="deploy an image and wait for the result")
    p.add_argument("app")
    p.add_argument("image", help="image with a tag or digest, e.g. ghcr.io/me/app@sha256:…")
    p.add_argument("--spec", metavar="FILE", help="full spec for this deploy (JSON file, - = stdin)")
    p.set_defaults(handler=cmd_deploy)
    p = sub.add_parser("rollback", parents=[common, wait], help="deploy an earlier version again")
    p.add_argument("app")
    p.add_argument("--revision", type=int, help="default: the previous version that was live")
    p.set_defaults(handler=cmd_rollback)
    p = sub.add_parser("deployment", parents=[common], help="one deployment by id")
    p.add_argument("deployment_id")
    p.add_argument("--wait", action="store_true", help="wait until it finishes")
    p.add_argument("--timeout", type=int, default=600)
    p.set_defaults(handler=cmd_deployment)
    p = sub.add_parser("run", parents=[common, wait], help="run a cronjob now and wait for it")
    p.add_argument("app")
    p.add_argument("--rerun", metavar="RUN_ID", help="run a finished run again (with the current live version)")
    p.set_defaults(handler=cmd_run, timeout=3600)  # 工作可能跑很久；--timeout 仍可改
    p = sub.add_parser("pause", parents=[common], help="stop a cronjob's schedule")
    p.add_argument("app")
    p.set_defaults(handler=cmd_pause)
    p = sub.add_parser("resume", parents=[common], help="resume a cronjob's schedule")
    p.add_argument("app")
    p.set_defaults(handler=cmd_resume)

    secrets = sub.add_parser("secrets", help="secret values for an application (write-only)")
    ssub = secrets.add_subparsers(dest="secrets_command", metavar="ACTION", required=True)
    p = ssub.add_parser("list", parents=[common], help="names and which env vars use them; never values")
    p.add_argument("app")
    p.set_defaults(handler=cmd_secrets_list)
    p = ssub.add_parser("set", parents=[common],
                        help="set a value: asked for at the terminal, or read from --from-file / stdin")
    p.add_argument("app")
    p.add_argument("name")
    p.add_argument("--from-file", metavar="FILE", help="read the value from a file (- = stdin)")
    p.set_defaults(handler=cmd_secrets_set)
    p = ssub.add_parser("unset", parents=[common], help="delete a secret (refused while the spec uses it)")
    p.add_argument("app")
    p.add_argument("name")
    p.set_defaults(handler=cmd_secrets_unset)

    tokens = sub.add_parser("tokens", help="access tokens with limited rights (admin only)")
    tsub = tokens.add_subparsers(dest="tokens_command", metavar="ACTION", required=True)
    p = tsub.add_parser("list", parents=[common], help="all tokens, with state and last use; never the token")
    p.set_defaults(handler=cmd_tokens_list)
    p = tsub.add_parser("create", parents=[common], help="create a token; it is printed once")
    p.add_argument("name", help="what it is for, e.g. 'GitHub Actions: my-api'")
    p.add_argument("--role", required=True, choices=("read", "deploy", "admin"),
                   help="read: look only; deploy: also deploy, roll back, run, change spec; admin: everything")
    p.add_argument("--app", action="append", metavar="APP",
                   help="only this application (repeat for more); default all")
    p.add_argument("--project", action="append", metavar="PROJECT",
                   help="only applications in this project, including ones created later (repeat for more); "
                        "not together with --app")
    p.add_argument("--expires-days", type=int, metavar="DAYS", help="default: never expires")
    p.set_defaults(handler=cmd_tokens_create)
    p = tsub.add_parser("revoke", parents=[common], help="stop a token from working, right away")
    p.add_argument("token_id")
    p.set_defaults(handler=cmd_tokens_revoke)

    projects = sub.add_parser("projects", help="projects: groups of applications with quotas (admin only)")
    psub = projects.add_subparsers(dest="projects_command", metavar="ACTION", required=True)
    quota = argparse.ArgumentParser(add_help=False)
    quota.add_argument("--cpu", help="total CPU limit of all pods, e.g. 4, 2500m; none = unlimited")
    quota.add_argument("--memory", help="total memory limit of all pods, e.g. 8Gi; none = unlimited")
    quota.add_argument("--max-apps", metavar="N", help="most applications; none = unlimited")
    quota.add_argument("--storage", help="total size of all application volumes, e.g. 20Gi; none = unlimited")
    p = psub.add_parser("list", parents=[common], help="all projects with usage and quota")
    p.set_defaults(handler=cmd_projects_list)
    p = psub.add_parser("get", parents=[common], help="one project")
    p.add_argument("project")
    p.set_defaults(handler=cmd_projects_get)
    p = psub.add_parser("create", parents=[common, quota],
                        help="create a project (default quota: 4 CPU, 8Gi, 20 applications, 20Gi of volumes)")
    p.add_argument("name")
    p.add_argument("--description")
    p.set_defaults(handler=cmd_projects_create)
    p = psub.add_parser("update", parents=[common, quota], help="change the description or quota")
    p.add_argument("project")
    p.add_argument("--description", help="'' clears it")
    p.set_defaults(handler=cmd_projects_update)
    p = psub.add_parser("delete", parents=[common], help="delete an empty project and its k3s namespace")
    p.add_argument("project")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p.set_defaults(handler=cmd_projects_delete)

    p = sub.add_parser("audit", parents=[common], help="who changed what (admin only), newest first, 90 days")
    p.add_argument("--app", help="only this application")
    p.add_argument("--actor", help="e.g. admin-token, console, 'token:ci my-api', 'mcp:Claude'")
    p.add_argument("--outcome", choices=("OK", "DENIED", "FAILED"))
    p.add_argument("--source", choices=("rest", "mcp"))
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(handler=cmd_audit)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "needs_client", True):
            return args.handler(Client.from_args(args), args)
        return args.handler(args)
    except CliError as exc:
        error_line(str(exc))
        return 1
    except KeyboardInterrupt:
        info("")
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
