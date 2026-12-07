-- 類型 etl 和 cronjob 運作完全相同，併成 cronjob（specs/application.md〈排程工作〉）。
-- 既有的 etl 改成 cronjob。k3s 上的資源不記類型（只有 mcp 有標籤），所以 k3s 不用動。
UPDATE applications SET type = 'cronjob' WHERE type = 'etl';
ALTER TABLE applications DROP CONSTRAINT ck_applications_type;
ALTER TABLE applications ADD CONSTRAINT ck_applications_type
    CHECK (type IN ('api', 'mcp', 'agent', 'cronjob'));
