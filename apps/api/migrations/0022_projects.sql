-- Project：把 Application 分組（specs/application.md〈Project〉）。每個專案在 k3s 有自己的 namespace 與資源上限。
-- `default` 專案沿用原本的 namespace（namespace = NULL = 平台設定的 APPS_NAMESPACE），現有 Application 原地不動。
-- 上限 NULL = 不限。default 預設不限；新專案的預設值由 API 帶。
CREATE TABLE projects (
    id                UUID PRIMARY KEY,
    name              VARCHAR(30) NOT NULL,
    description       TEXT,
    namespace         VARCHAR(63),
    cpu_millis        INTEGER CONSTRAINT ck_projects_cpu CHECK (cpu_millis IS NULL OR cpu_millis > 0),
    memory_mib        INTEGER CONSTRAINT ck_projects_memory CHECK (memory_mib IS NULL OR memory_mib > 0),
    max_applications  INTEGER CONSTRAINT ck_projects_apps CHECK (max_applications IS NULL OR max_applications > 0),
    created_at        TIMESTAMPTZ NOT NULL,
    updated_at        TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX uq_projects_name ON projects (name);
CREATE UNIQUE INDEX uq_projects_namespace ON projects (namespace) WHERE namespace IS NOT NULL;

INSERT INTO projects (id, name, description, namespace, created_at, updated_at)
VALUES ('00000000-0000-7000-8000-000000000001', 'default', 'Applications created before projects existed',
        NULL, now(), now());

-- 每個 Application 屬於一個專案。不能搬（換專案 = 換 namespace，要刪掉重建）。
ALTER TABLE applications ADD COLUMN project_id UUID REFERENCES projects (id);
UPDATE applications SET project_id = '00000000-0000-7000-8000-000000000001';
ALTER TABLE applications ALTER COLUMN project_id SET NOT NULL;
CREATE INDEX ix_applications_project ON applications (project_id);

-- token 可以限定專案（和限定 Application 二選一）；MCP key 的管理工具也可以限定專案。
ALTER TABLE access_tokens ADD COLUMN projects TEXT[];
ALTER TABLE access_tokens ADD CONSTRAINT ck_access_tokens_one_scope
    CHECK (applications IS NULL OR projects IS NULL);
ALTER TABLE access_tokens DROP CONSTRAINT ck_access_tokens_admin_unscoped;
ALTER TABLE access_tokens ADD CONSTRAINT ck_access_tokens_admin_unscoped
    CHECK (role <> 'admin' OR (applications IS NULL AND projects IS NULL));
ALTER TABLE mcp_keys ADD COLUMN application_projects TEXT[];
