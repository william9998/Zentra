"""Application 的用量與流量（specs/application.md〈用量與流量〉）。

- 用量：每個 Pod 現在用了多少 CPU / 記憶體。worker 問 k3s 內建的 metrics-server（api 沒有 kubeconfig）。
- 流量：最近 1 小時經過入口的請求數、5xx 比例、回應時間 P95。問監控主機的 Prometheus（`PROMETHEUS_URL`），
  數字是 Traefik 的（monitoring/server/prometheus/prometheus.yml 的 k3s-traefik）。

平台不依賴監控：任何一邊拿不到，那一塊是 null 並說明原因，另一塊照常回。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from apps.api.config import get_settings
from apps.api.enums import ApplicationType
from apps.api.rows import Application
from apps.api.schemas import ApplicationPodUsage, ApplicationTraffic, ApplicationTrafficPoint
from apps.api.tasks import inspect_app

log = logging.getLogger(__name__)

WINDOW_SECONDS = 3600
STEP_SECONDS = 120
PROMETHEUS_TIMEOUT_SECONDS = 5.0
#: 同一個 app 的流量多久內共用一次查詢。Prometheus 本來就 15 秒才抓一次（scrape_interval），
#: 更常問也不會變；很多人同時開著頁面時，一次查詢六條 PromQL 會把 Prometheus 拖慢（CAPACITY.md 的 E）。
TRAFFIC_CACHE_SECONDS = 15.0
_TRAFFIC_CACHE_MAX = 1000
_traffic_cache: dict[tuple[str, str], tuple[float, asyncio.Task]] = {}


async def usage(app_name: str, *, timeout: float) -> tuple[list[ApplicationPodUsage], str | None]:
    result = await asyncio.to_thread(inspect_app, app_name, "usage", {}, timeout=timeout)
    if result is None:
        return [], "WORKER_TIMEOUT"
    error = result.get("error")
    if error:
        return [], error.get("reason") or "K3S_ERROR"
    body = result["usage"]
    return [ApplicationPodUsage(**pod) for pod in body["pods"]], body.get("error")


def traefik_service(namespace: str, app_name: str) -> str:
    """Traefik 給 Ingress 後端取的名字：`<namespace>-<Service 名>-<port>@kubernetes`（Service 是 `app-<名稱>`:80）。"""
    return f"{namespace}-app-{app_name}-80@kubernetes"


def _has_ingress(app: Application) -> bool:
    kind = ApplicationType(app.type)
    return not (kind.is_job or kind.is_worker) and (app.spec or {}).get("expose") == "public"


def _number(raw: str) -> float | None:
    value = float(raw)
    return None if math.isnan(value) or math.isinf(value) else value


async def _query(client: httpx.AsyncClient, promql: str, *, start: float | None = None,
                 end: float | None = None) -> list[dict[str, Any]]:
    if start is None:
        response = await client.get("/api/v1/query", params={"query": promql, "time": end})
    else:
        response = await client.get("/api/v1/query_range",
                                    params={"query": promql, "start": start, "end": end, "step": STEP_SECONDS})
    response.raise_for_status()
    body = response.json()
    if body.get("status") != "success":
        raise httpx.HTTPError(f"prometheus: {body.get('error')}")
    return body["data"]["result"]


def _scalar(result: list[dict[str, Any]]) -> float | None:
    return _number(result[0]["value"][1]) if result else None


def _series(result: list[dict[str, Any]]) -> dict[float, float | None]:
    return {float(at): _number(raw) for at, raw in result[0]["values"]} if result else {}


async def traffic(app: Application, namespace: str) -> tuple[ApplicationTraffic | None, str | None]:
    if not _has_ingress(app):
        return None, "NO_INGRESS"
    url = get_settings().prometheus_url.rstrip("/")
    if not url:
        return None, "NOT_CONFIGURED"
    # 同時進來的請求共用同一個查詢（存的是 Task），結果留 TRAFFIC_CACHE_SECONDS。
    key = (namespace, app.name)
    now = time.monotonic()
    cached = _traffic_cache.get(key)
    if cached is None or cached[0] <= now:
        if len(_traffic_cache) >= _TRAFFIC_CACHE_MAX:
            for stale in [k for k, (expires, _) in _traffic_cache.items() if expires <= now]:
                del _traffic_cache[stale]
            if len(_traffic_cache) >= _TRAFFIC_CACHE_MAX:
                _traffic_cache.clear()
        cached = (now + TRAFFIC_CACHE_SECONDS, asyncio.ensure_future(_query_traffic(url, namespace, app.name)))
        _traffic_cache[key] = cached
    return await asyncio.shield(cached[1])


async def _query_traffic(url: str, namespace: str, app_name: str) -> tuple[ApplicationTraffic | None, str | None]:
    service = traefik_service(namespace, app_name)
    requests = f'traefik_service_requests_total{{service="{service}"}}'
    errors = f'traefik_service_requests_total{{service="{service}", code=~"5.."}}'
    buckets = f'traefik_service_request_duration_seconds_bucket{{service="{service}"}}'
    window = f"{WINDOW_SECONDS // 60}m"
    end = time.time()
    start = end - WINDOW_SECONDS
    try:
        async with httpx.AsyncClient(base_url=url, timeout=PROMETHEUS_TIMEOUT_SECONDS) as client:
            rpm, ratio, p95, total, failed, p95_total = await asyncio.gather(
                _query(client, f"sum(rate({requests}[5m])) * 60", start=start, end=end),
                _query(client, f"sum(rate({errors}[5m])) / sum(rate({requests}[5m]))", start=start, end=end),
                _query(client, f"histogram_quantile(0.95, sum by (le) (rate({buckets}[5m]))) * 1000",
                       start=start, end=end),
                _query(client, f"sum(increase({requests}[{window}]))", end=end),
                _query(client, f"sum(increase({errors}[{window}]))", end=end),
                _query(client, f"histogram_quantile(0.95, sum by (le) (increase({buckets}[{window}]))) * 1000",
                       end=end),
            )
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("prometheus query for app %s failed: %s", app_name, exc)
        return None, "UNREACHABLE"
    rpm_points, ratio_points, p95_points = _series(rpm), _series(ratio), _series(p95)
    requests_total = round(_scalar(total) or 0)
    errors_total = round(_scalar(failed) or 0)
    return ApplicationTraffic(
        window_seconds=WINDOW_SECONDS, step_seconds=STEP_SECONDS,
        requests=requests_total, errors_5xx=errors_total,
        error_ratio=round(errors_total / requests_total, 4) if requests_total else None,
        p95_ms=_round(_scalar(p95_total)),
        points=[ApplicationTrafficPoint(
            at=datetime.fromtimestamp(at, UTC), requests_per_minute=round(value or 0, 2),
            error_ratio=_round(ratio_points.get(at), 4), p95_ms=_round(p95_points.get(at)))
            for at, value in sorted(rpm_points.items())],
    ), None


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)
