-- Application 的機密（specs/application.md §機密）。值用 ZENTRA_APPS_SECRET_KEY 加密，只寫不讀。
-- spec.secrets 用名稱引用（{"DATABASE_URL": "db-url"}），revision 只存名稱、不存值：
-- 換值不會產生新 revision，下一次部署起生效。Application 刪掉時跟著刪。
CREATE TABLE application_secrets (
    application_id UUID NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
    name VARCHAR(64) NOT NULL,
    ciphertext TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (application_id, name)
);
