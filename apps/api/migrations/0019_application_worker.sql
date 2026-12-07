-- 背景工作（type = worker，specs/application.md〈背景工作〉）：常駐、不聽 port、沒有網址。
ALTER TABLE applications DROP CONSTRAINT ck_applications_type;
ALTER TABLE applications ADD CONSTRAINT ck_applications_type
    CHECK (type IN ('api', 'mcp', 'agent', 'cronjob', 'worker'));
