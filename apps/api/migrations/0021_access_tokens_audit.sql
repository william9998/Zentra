-- 限定權限的 token 與操作紀錄（specs/api.md〈認證〉〈操作紀錄〉）。

-- 管理者發給 CI、腳本、其他人的 token：read / deploy 只碰得到 Application 的 API，admin 等於管理者 token。
-- applications 有值 = 只能碰這幾個 Application（依名稱）；NULL = 全部。只存 SHA-256，明文只在發放時出現一次。
-- 撤銷是軟的（revoked_at），操作紀錄還指得到它。
CREATE TABLE access_tokens (
    id            UUID PRIMARY KEY,
    name          VARCHAR(128) NOT NULL,
    role          VARCHAR(16) NOT NULL
        CONSTRAINT ck_access_tokens_role CHECK (role IN ('read', 'deploy', 'admin')),
    applications  TEXT[],
    token_hash    CHAR(64) NOT NULL,
    token_prefix  VARCHAR(16) NOT NULL,
    created_by    VARCHAR(64) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    expires_at    TIMESTAMPTZ,
    last_used_at  TIMESTAMPTZ,
    revoked_at    TIMESTAMPTZ,
    CONSTRAINT ck_access_tokens_admin_unscoped CHECK (role <> 'admin' OR applications IS NULL)
);
CREATE UNIQUE INDEX uq_access_tokens_hash ON access_tokens (token_hash);

-- 每一個修改動作一筆（REST 的非 GET、MCP 的管理工具），被權限擋下的讀取也記。只看資料的不記。
-- 留 90 天（app 寫入時順手刪更舊的）。
CREATE TABLE audit_events (
    id                UUID PRIMARY KEY,
    created_at        TIMESTAMPTZ NOT NULL,
    source            VARCHAR(8) NOT NULL
        CONSTRAINT ck_audit_events_source CHECK (source IN ('rest', 'mcp')),
    actor             VARCHAR(64) NOT NULL,
    access_token_id   UUID REFERENCES access_tokens (id) ON DELETE SET NULL,
    mcp_key_id        UUID REFERENCES mcp_keys (id) ON DELETE SET NULL,
    action            VARCHAR(128) NOT NULL,
    method            VARCHAR(8),
    path              VARCHAR(512),
    application_name  VARCHAR(64),
    status_code       INTEGER,
    outcome           VARCHAR(8) NOT NULL
        CONSTRAINT ck_audit_events_outcome CHECK (outcome IN ('OK', 'DENIED', 'FAILED')),
    error_code        VARCHAR(64)
);
CREATE INDEX ix_audit_events_created ON audit_events (created_at DESC, id DESC);
CREATE INDEX ix_audit_events_app ON audit_events (application_name, created_at DESC);
