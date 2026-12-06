-- Application：使用者自己開 port 的服務（API / MCP / Agent），跑在 k3s（specs/application.md）。
-- 和 agents 是兩套東西：agents 是「平台派工、容器拉工作」，applications 是「容器自己接請求」。
--
-- 三張表：
--   applications             一個服務。spec 是「下一次部署要用的設定」
--   application_revisions    一個不可變的組合：image digest + 當時的 spec。同組合只會有一筆
--   application_deployments  一次「把某個 revision 帶上線」的請求，非同步，由 worker 執行

CREATE TABLE applications (
    id UUID NOT NULL,
    -- k3s 資源名（app-<name>）與網址（<name>.<domain>）都用它，所以是 DNS label 的子集。
    -- 最長 30：路徑參數可以放名稱或 UUID（36 字），長度就分得開。
    name VARCHAR(30) NOT NULL,
    type VARCHAR(16) NOT NULL,
    description TEXT,
    spec JSONB NOT NULL,
    -- 現在線上的版本。NULL = 還沒有成功部署過。
    live_revision_id UUID,
    -- 刪除已登記、worker 還在收 k3s 資源。收完整列刪掉。
    deleting_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (name),
    CONSTRAINT ck_applications_name CHECK (name ~ '^[a-z]([a-z0-9-]{0,28}[a-z0-9])?$'),
    CONSTRAINT ck_applications_type CHECK (type IN ('api', 'mcp', 'agent'))
);

CREATE TABLE application_revisions (
    id UUID NOT NULL,
    application_id UUID NOT NULL,
    -- 每個 Application 從 1 開始。
    number INTEGER NOT NULL,
    -- repository@sha256:<64hex>，原樣保存，永不改寫。
    image_ref TEXT NOT NULL,
    image_digest VARCHAR(71) NOT NULL,
    spec JSONB NOT NULL,
    -- spec 正規化後的 SHA-256：同 digest + 同 spec 重用同一個 revision。
    spec_hash VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (application_id, number),
    UNIQUE (application_id, image_digest, spec_hash),
    FOREIGN KEY (application_id) REFERENCES applications (id) ON DELETE CASCADE
);

ALTER TABLE applications ADD FOREIGN KEY (live_revision_id)
    REFERENCES application_revisions (id) ON DELETE SET NULL;

CREATE TABLE application_deployments (
    id UUID NOT NULL,
    application_id UUID NOT NULL,
    revision_id UUID NOT NULL,
    -- 開始時線上的版本（失敗時退回它）。PENDING 時還不知道。
    previous_revision_id UUID,
    status VARCHAR(16) NOT NULL,
    error JSONB,
    -- 呼叫端帶的 Idempotency-Key；同 key 同內容回同一筆，不同內容 409。
    idempotency_key VARCHAR(128),
    request_hash VARCHAR(64) NOT NULL,
    -- 誰發起的（admin / console / anonymous）。之後有使用者與 CI token 時換成真身分。
    actor VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    started_at TIMESTAMP WITH TIME ZONE,
    finished_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (id),
    FOREIGN KEY (application_id) REFERENCES applications (id) ON DELETE CASCADE,
    FOREIGN KEY (revision_id) REFERENCES application_revisions (id) ON DELETE CASCADE,
    FOREIGN KEY (previous_revision_id) REFERENCES application_revisions (id) ON DELETE SET NULL,
    CONSTRAINT ck_application_deployments_status
        CHECK (status IN ('PENDING', 'IN_PROGRESS', 'SUCCEEDED', 'FAILED', 'SUPERSEDED'))
);

CREATE UNIQUE INDEX ux_application_deployments_idempotency
    ON application_deployments (application_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX ix_application_deployments_app_created
    ON application_deployments (application_id, created_at DESC);
-- worker 每分鐘撿漏：卡在 PENDING / IN_PROGRESS 的部署。
CREATE INDEX ix_application_deployments_open
    ON application_deployments (created_at) WHERE status IN ('PENDING', 'IN_PROGRESS');
