-- AI 透過 /mcp 管理 Application（specs/mcp.md〈管理 Application〉）。
-- MCP key 預設只看得到勾選的 Agent；開了這個才多出管理 Application 的工具。
ALTER TABLE mcp_keys ADD COLUMN manage_applications BOOLEAN NOT NULL DEFAULT FALSE;

-- AI 不能直接刪 Application，只能申請；人在 Console 同意才刪（24 小時沒處理就失效）。
-- Application 刪掉時申請跟著刪（CASCADE）。
CREATE TABLE application_delete_requests (
    id              UUID PRIMARY KEY,
    application_id  UUID NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
    status          VARCHAR(16) NOT NULL
        CONSTRAINT ck_app_delete_requests_status CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED')),
    reason          TEXT,
    requested_by    VARCHAR(64) NOT NULL,
    mcp_key_id      UUID REFERENCES mcp_keys (id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL,
    expires_at      TIMESTAMPTZ NOT NULL,
    decided_at      TIMESTAMPTZ,
    decided_by      VARCHAR(64)
);
-- 一個 Application 同時只有一筆待處理的申請（AI 重複申請拿回同一筆）。
CREATE UNIQUE INDEX uq_app_delete_requests_pending
    ON application_delete_requests (application_id) WHERE status = 'PENDING';
CREATE INDEX ix_app_delete_requests_status ON application_delete_requests (status, created_at DESC);
