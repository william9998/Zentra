-- 使用者帳號（specs/api.md〈使用者〉）：只有一個組織，人用專案分組；邀請制，不開放自己註冊。

-- 一個人。email 一律存小寫。密碼只存 scrypt 的結果（`apps/api/services/users.py`）。
-- 平台管理者（is_admin）什麼都能做；其他人只碰得到 user_projects 列出的專案。
-- 停用（disabled_at）是軟的：操作紀錄、部署的「誰做的」還指得到他；停用時他的登入一起刪掉。
CREATE TABLE users (
    id             UUID PRIMARY KEY,
    email          VARCHAR(254) NOT NULL,
    name           VARCHAR(64) NOT NULL,
    password_hash  TEXT NOT NULL,
    is_admin       BOOLEAN NOT NULL DEFAULT FALSE,
    created_by     VARCHAR(64) NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL,
    last_login_at  TIMESTAMPTZ,
    disabled_at    TIMESTAMPTZ,
    CONSTRAINT ck_users_email_lower CHECK (email = lower(email))
);
CREATE UNIQUE INDEX uq_users_email ON users (email);

-- 一個人在一個專案裡能做什麼：read（看）/ deploy（看 + 部署），規則同限定權限的 token。
-- 管理者不需要列（全部都能）；專案刪掉，這裡跟著刪。
CREATE TABLE user_projects (
    user_id     UUID NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    project_id  UUID NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    role        VARCHAR(16) NOT NULL
        CONSTRAINT ck_user_projects_role CHECK (role IN ('read', 'deploy')),
    PRIMARY KEY (user_id, project_id)
);
CREATE INDEX ix_user_projects_project ON user_projects (project_id);

-- 管理者產生的一次性連結：邀請（invite，接受時建立帳號）或重設密碼（reset，指向已有帳號）。
-- 只存 SHA-256，明文只在產生時出現一次。用過（used_at）、撤銷（revoked_at）、過期都失效。
-- projects：邀請時要給的專案權限 [{"project": 名稱, "role": "read" | "deploy"}]；接受時才寫進 user_projects。
CREATE TABLE user_links (
    id          UUID PRIMARY KEY,
    kind        VARCHAR(8) NOT NULL
        CONSTRAINT ck_user_links_kind CHECK (kind IN ('invite', 'reset')),
    email       VARCHAR(254) NOT NULL,
    user_id     UUID REFERENCES users (id) ON DELETE CASCADE,
    is_admin    BOOLEAN NOT NULL DEFAULT FALSE,
    projects    JSONB NOT NULL DEFAULT '[]',
    token_hash  CHAR(64) NOT NULL,
    created_by  VARCHAR(64) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    revoked_at  TIMESTAMPTZ,
    CONSTRAINT ck_user_links_reset_user CHECK (kind <> 'reset' OR user_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_user_links_hash ON user_links (token_hash);
CREATE INDEX ix_user_links_email ON user_links (email, created_at DESC);

-- Console 的登入（HttpOnly cookie 裡放的是隨機字串，這裡只存 SHA-256）。
-- 伺服器端保存：登出、停用、改密碼、重設密碼時直接刪掉，下一個請求就 401。
CREATE TABLE user_sessions (
    id            UUID PRIMARY KEY,
    user_id       UUID NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    token_hash    CHAR(64) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    expires_at    TIMESTAMPTZ NOT NULL,
    last_seen_at  TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX uq_user_sessions_hash ON user_sessions (token_hash);
CREATE INDEX ix_user_sessions_user ON user_sessions (user_id);
