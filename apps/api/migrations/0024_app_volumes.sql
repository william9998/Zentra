-- Application 的硬碟（specs/application.md〈硬碟〉）：每個 Application 最多一顆，掛在 /data。
-- 硬碟屬於 Application（不屬於某個版本）：換版、回滾、重啟都留著，刪 Application 才一起刪。
-- volume_gib = 平台記帳用的大小（k3s 的 local-path 不硬擋、也不能改大小，見 spec）；NULL = 沒有硬碟。
-- 實際用量由 worker 每 5 分鐘量一次（量不到就是 NULL）。
ALTER TABLE applications
    ADD COLUMN volume_gib INTEGER CONSTRAINT ck_applications_volume CHECK (volume_gib IS NULL OR volume_gib > 0),
    ADD COLUMN volume_used_bytes BIGINT,
    ADD COLUMN volume_measured_at TIMESTAMPTZ;

-- 專案的硬碟總量上限（GiB）；NULL = 不限。default 專案不限，其他既有專案給新專案的預設值 20。
ALTER TABLE projects
    ADD COLUMN storage_gib INTEGER CONSTRAINT ck_projects_storage CHECK (storage_gib IS NULL OR storage_gib > 0);
UPDATE projects SET storage_gib = 20 WHERE name <> 'default';
