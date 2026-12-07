-- 排程工作（type = cronjob / etl，specs/application.md〈排程工作〉）。
-- 暫停排程記在 Application 上（不是 spec：spec 一改就是新版本，暫停只是開關）。
ALTER TABLE applications ADD COLUMN IF NOT EXISTS schedule_paused_at TIMESTAMPTZ;
ALTER TABLE applications DROP CONSTRAINT ck_applications_type;
ALTER TABLE applications ADD CONSTRAINT ck_applications_type
    CHECK (type IN ('api', 'mcp', 'agent', 'cronjob', 'etl'));

-- 每次執行一筆。k3s 的 Job 跑完會收掉，這裡是長期紀錄：結果、原因、log 最後 64 KB。
-- 每個 Application 只留最近 100 筆（worker 同步時刪舊的）。
CREATE TABLE application_runs (
    id              UUID PRIMARY KEY,
    application_id  UUID NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
    revision_id     UUID REFERENCES application_revisions (id) ON DELETE SET NULL,
    -- 帶它上線的那次部署（k3s 的機密快照以它命名）。
    deployment_id   UUID REFERENCES application_deployments (id) ON DELETE SET NULL,
    trigger         VARCHAR(16) NOT NULL,   -- SCHEDULE / MANUAL / RERUN
    status          VARCHAR(16) NOT NULL,   -- PENDING / RUNNING / SUCCEEDED / FAILED
    rerun_of        UUID REFERENCES application_runs (id) ON DELETE SET NULL,
    job_name        VARCHAR(63) NOT NULL UNIQUE,  -- k3s Job 名稱
    actor           VARCHAR(32),            -- 手動觸發的人；排程是 NULL
    idempotency_key VARCHAR(128),
    scheduled_at    TIMESTAMPTZ,            -- 排程本來該跑的時間
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at      TIMESTAMPTZ,
    finished_at     TIMESTAMPTZ,
    exit_code       INTEGER,
    reason          VARCHAR(64),            -- 例 OOMKilled、DeadlineExceeded、Error、ImagePullBackOff
    message         TEXT,
    log_tail        TEXT,
    log_truncated   BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX application_runs_app_created ON application_runs (application_id, created_at DESC, id DESC);
CREATE INDEX application_runs_open ON application_runs (status) WHERE status IN ('PENDING', 'RUNNING');
CREATE UNIQUE INDEX application_runs_idempotency ON application_runs (application_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
