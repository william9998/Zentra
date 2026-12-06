-- BYOR（specs/application.md §私有 registry）：使用者自己的 registry 的唯讀憑證。
-- 一個 registry 主機一組（ghcr.io、docker.io、xxx.dkr.ecr…）；部署時依 image 的主機自動套用。
-- 密碼用 ZENTRA_REGISTRY_SECRET_KEY 加密（不是 ZENTRA_SECRET_KEY）：worker 要拿明文建 k3s 的 pull secret，
-- 但 worker 不該解得開 Agent 的 LLM 金鑰，所以兩把分開。
CREATE TABLE registry_credentials (
    id UUID NOT NULL,
    host VARCHAR(255) NOT NULL,
    username VARCHAR(255) NOT NULL,
    ciphertext TEXT NOT NULL,
    last_four VARCHAR(4) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (host)
);

-- image 有哪些平台（例 ["linux/amd64","linux/arm64"]），部署前和節點比對。NULL = 沒查到（舊資料）。
ALTER TABLE application_revisions ADD COLUMN platforms JSONB;
-- 呼叫端原本送的 image（可能是 tag，例 ghcr.io/me/app:v1）。revision 存的是解析後的 digest。
ALTER TABLE application_deployments ADD COLUMN requested_image TEXT;
