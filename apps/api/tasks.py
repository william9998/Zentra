"""Celery 生產端。

**刻意只用 send_task(字串任務名)**，這樣 `api` 永遠不 import `apps.worker.tasks.*`——
那條 import 會把 docker SDK 與沙盒 driver 一起拉進 api 行程，而 api 不該碰那些東西。
"""

from celery import Celery

from apps.api.config import get_settings

_settings = get_settings()

RUN_TASK_NAME = "zentra.run.execute"
RUN_QUEUE = "q.run"
BUILD_TASK_NAME = "zentra.build.execute"
BUILD_QUEUE = "q.build"
#: 查 Application 實況（狀態、log、用量）專用：worker 容器裡另一個行程、自己的名額，部署再多也不用排在後面。
INSPECT_QUEUE = "q.inspect"
# 容器生命週期（ZEN-015）。走 q.build 而不是 q.run —— 它跟發布一樣是慢的、
# 會拉 image 的工作，塞進 q.run 會卡住真正的 Run 派工。
CONTAINER_TASK_NAME = "zentra.container.apply"
# 常駐容器回寫結果後由 worker 裁決終態（ZEN-015）。走 q.run：它很快，
# 而且跟 Run 的生命週期同一件事。
FINALIZE_TASK_NAME = "zentra.run.finalize"
# 刪 Agent 之後的平台外清理（ADR-0013）。走 q.build：它要停容器、刪 image，
# 跟發布一樣慢，塞進 q.run 會卡住真正的 Run 派工。
PURGE_TASK_NAME = "zentra.agent.purge"
# k3s 模式：Console 開著容器卡時更新 Pod 清單快照。走 q.build：它要連 k3s。
K3S_SNAPSHOT_TASK_NAME = "zentra.container.k3s_snapshot"

# Application（specs/application.md）：部署與刪除都要連 k3s、會等很久，走 q.build。
APP_DEPLOY_TASK_NAME = "zentra.app.deploy"
APP_TEARDOWN_TASK_NAME = "zentra.app.teardown"
APP_RUN_TASK_NAME = "zentra.app.start_run"
APP_SCHEDULE_TASK_NAME = "zentra.app.sync_schedule"
#: 查 k3s 上的實況（狀態、log）。api 同步等結果，所以有逾時。
APP_INSPECT_TASK_NAME = "zentra.app.inspect"
#: Project（specs/application.md〈Project〉）：建 / 改 / 收 k3s 的 namespace 與上限。
PROJECT_SYNC_TASK_NAME = "zentra.project.sync"
PROJECT_DELETE_TASK_NAME = "zentra.project.delete"

_producer = Celery("zentra-producer", broker=_settings.redis_url, backend=_settings.redis_url)
_producer.conf.task_routes = {
    RUN_TASK_NAME: {"queue": RUN_QUEUE},
    BUILD_TASK_NAME: {"queue": BUILD_QUEUE},
    CONTAINER_TASK_NAME: {"queue": BUILD_QUEUE},
    FINALIZE_TASK_NAME: {"queue": RUN_QUEUE},
    PURGE_TASK_NAME: {"queue": BUILD_QUEUE},
    K3S_SNAPSHOT_TASK_NAME: {"queue": BUILD_QUEUE},
    APP_DEPLOY_TASK_NAME: {"queue": BUILD_QUEUE},
    APP_TEARDOWN_TASK_NAME: {"queue": BUILD_QUEUE},
    APP_INSPECT_TASK_NAME: {"queue": INSPECT_QUEUE},
    APP_RUN_TASK_NAME: {"queue": BUILD_QUEUE},
    APP_SCHEDULE_TASK_NAME: {"queue": BUILD_QUEUE},
    PROJECT_SYNC_TASK_NAME: {"queue": BUILD_QUEUE},
    PROJECT_DELETE_TASK_NAME: {"queue": BUILD_QUEUE},
}


def dispatch_run(run_id: str) -> str:
    result = _producer.send_task(RUN_TASK_NAME, args=[run_id], task_id=run_id)
    return result.id


def dispatch_build(agent_version_id: str) -> str:
    result = _producer.send_task(
        BUILD_TASK_NAME, args=[agent_version_id], task_id=f"build:{agent_version_id}"
    )
    return result.id


def _dispatch_container(container_uuid: str, action: str) -> str:
    """把容器的期望狀態交給 worker 去實現。

    **api 只寫 DB 與發任務，不碰 Docker** —— docker.sock 仍然只掛在 worker 上。
    task_id 帶上動作，因為同一個容器的「停止」與「重啟」不該互相去重掉。
    """
    result = _producer.send_task(
        CONTAINER_TASK_NAME, args=[container_uuid, action],
        task_id=f"container:{action}:{container_uuid}",
    )
    return result.id


def dispatch_container_start(container_uuid: str) -> str:
    return _dispatch_container(container_uuid, "start")


def dispatch_container_restart(container_uuid: str) -> str:
    return _dispatch_container(container_uuid, "restart")


def dispatch_container_stop(container_uuid: str) -> str:
    return _dispatch_container(container_uuid, "stop")


def dispatch_k3s_snapshot(agent_id: str) -> str:
    return _producer.send_task(K3S_SNAPSHOT_TASK_NAME, args=[agent_id]).id


def dispatch_finalize(run_id: str) -> str:
    """常駐容器回寫結果 → 請 worker 裁決終態。

    task_id 帶前綴避免與 `dispatch_run` 的 task_id（就是 run_id）相撞。
    """
    result = _producer.send_task(
        FINALIZE_TASK_NAME, args=[run_id], task_id=f"finalize:{run_id}"
    )
    return result.id


def dispatch_agent_purge(payload: dict) -> str:
    """Agent 已經從 DB 刪掉了，請 worker 收掉容器與 image。

    **payload 帶著要清的東西，不是 agent_id 而已** —— DB 裡已經查不到了，
    worker 再去查只會查到空的。
    """
    result = _producer.send_task(
        PURGE_TASK_NAME, args=[payload],
        task_id=f"purge:{payload.get('agent_id')}",
    )
    return result.id


def dispatch_app_deploy(deployment_id: str) -> str:
    """請 worker 執行一筆部署。重送沒關係：worker 只處理還是 PENDING 的。"""
    return _producer.send_task(APP_DEPLOY_TASK_NAME, args=[deployment_id]).id


def dispatch_app_run(run_id: str) -> str:
    """請 worker 把一筆手動 / 重跑的執行交給 k3s。重送沒關係：worker 只處理還是 PENDING 的。"""
    return _producer.send_task(APP_RUN_TASK_NAME, args=[run_id]).id


def dispatch_app_schedule(application_id: str) -> str:
    """請 worker 讓 k3s 的排程跟上 DB（暫停 / 恢復）。"""
    return _producer.send_task(APP_SCHEDULE_TASK_NAME, args=[application_id]).id


def dispatch_app_teardown(application_id: str) -> str:
    """請 worker 收掉一個已登記刪除的 Application 的 k3s 資源，再刪 DB 列。"""
    return _producer.send_task(APP_TEARDOWN_TASK_NAME, args=[application_id]).id


def dispatch_project_sync(project_id: str) -> str:
    """請 worker 讓專案的 namespace、權限、網路規則與上限跟上 DB。重送沒關係。"""
    return _producer.send_task(PROJECT_SYNC_TASK_NAME, args=[project_id]).id


def dispatch_project_delete(namespace: str) -> str:
    """請 worker 刪掉已刪除專案的 namespace（裡面已經沒有 Application）。"""
    return _producer.send_task(PROJECT_DELETE_TASK_NAME, args=[namespace]).id


def inspect_app(app_name: str, kind: str, params: dict, *, timeout: float) -> dict | None:
    """請 worker 讀 k3s 的實況並**等它回來**（api 沒有 kubeconfig）。逾時回 None。

    任務帶 `expires`：worker 忙到逾時後才撿到，就直接丟掉，不白做。
    """
    from celery.exceptions import TimeoutError as CeleryTimeout

    result = _producer.send_task(APP_INSPECT_TASK_NAME, args=[app_name, kind, params], expires=timeout)
    try:
        return result.get(timeout=timeout)
    except CeleryTimeout:
        return None
    finally:
        result.forget()
