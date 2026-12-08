from celery import Celery
from celery.signals import worker_init, worker_process_init

from apps.api.config import check_production, get_settings

_settings = get_settings()

celery_app = Celery(
    "zentra",
    broker=_settings.redis_url,     # ADR-0005：broker 與 result 都是 Redis，不用 RabbitMQ
    backend=_settings.redis_url,
    include=["apps.worker.tasks.run", "apps.worker.tasks.build", "apps.worker.tasks.container",
             "apps.worker.tasks.applications"],
)

celery_app.conf.update(
    task_acks_late=True,            # 沙盒跑到一半 worker 掛掉 → 任務重回佇列
    worker_prefetch_multiplier=1,   # 長任務不要預取
    task_reject_on_worker_lost=True,
    task_track_started=True,
    task_default_queue="q.run",
    task_routes={
        "zentra.run.execute": {"queue": "q.run"},
        "zentra.build.execute": {"queue": "q.build"},
        # 容器生命週期走 q.build：它跟發布一樣會拉 image、會慢，
        # 塞進 q.run 會卡住真正的 Run 派工。
        "zentra.container.apply": {"queue": "q.build"},
        "zentra.version.retire": {"queue": "q.build"},
        "zentra.container.drain_other_versions": {"queue": "q.build"},
        "zentra.container.k3s_snapshot": {"queue": "q.build"},
        # Application（specs/application.md）：要連 k3s、會等新版本上線，跟發布一樣慢。
        "zentra.app.deploy": {"queue": "q.build"},
        "zentra.app.teardown": {"queue": "q.build"},
        "zentra.app.sweep": {"queue": "q.build"},
        # 查實況走自己的佇列（worker 容器裡的 inspect 行程，apps/worker/start.sh）：api 同步等、15 秒逾時，
        # 不能排在部署後面。
        "zentra.app.inspect": {"queue": "q.inspect"},
        "zentra.app.mcp_gates": {"queue": "q.build"},
        "zentra.app.start_run": {"queue": "q.build"},
        "zentra.app.sync_schedule": {"queue": "q.build"},
        "zentra.app.sync_runs": {"queue": "q.build"},
        "zentra.app.measure_volumes": {"queue": "q.build"},
        "zentra.project.sync": {"queue": "q.build"},
        "zentra.project.network": {"queue": "q.build"},
        "zentra.project.delete": {"queue": "q.build"},
    },
    timezone="UTC",
    enable_utc=True,
    # 閒置容器回收（ZEN-015）。容器現在會被第一筆 Run 自動拉起來，
    # **自動產生的東西必須自動消失** —— 使用者沒按過啟動，也不會想到要按停止。
    #
    # ⚠️ 這個排程靠 worker 的 `-B`（embedded beat）驅動，所以**只能有一個 worker**。
    #    要多開 worker 就得把 beat 拆成獨立行程，否則每個 worker 都會各掃一次。
    #    ADR-0005 是單機單 worker，所以現在這樣可以。
    beat_schedule={
        "sweep-idle-containers": {
            "task": "zentra.container.sweep_idle",
            "schedule": 60.0,
            "options": {"queue": "q.build"},
        },
        "application-mcp-gates": {
            "task": "zentra.app.mcp_gates",
            "schedule": 5.0,
            "options": {"queue": "q.build", "expires": 5},
        },
        "sync-application-runs": {
            "task": "zentra.app.sync_runs",
            "schedule": 10.0,
            "options": {"queue": "q.build", "expires": 10},
        },
        "measure-application-volumes": {
            "task": "zentra.app.measure_volumes",
            "schedule": 60.0,
            "options": {"queue": "q.build", "expires": 60},
        },
        "sweep-application-deployments": {
            "task": "zentra.app.sweep",
            "schedule": 60.0,
            "options": {"queue": "q.build"},
        },
    },
)


@worker_process_init.connect
def _discard_inherited_db_connection(**_kwargs: object) -> None:
    from apps.worker.db import reset_connection

    reset_connection()


@worker_init.connect
def _check_production(**_kwargs: object) -> None:
    """正式環境少了金鑰就不啟動（apps/api/config.py `check_production`）。api 也 import 這個檔，所以掛在 worker 啟動時。"""
    check_production(_settings, "worker")
