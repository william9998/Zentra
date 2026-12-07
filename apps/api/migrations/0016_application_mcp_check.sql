-- MCP 檢查的結果（type = mcp 的 Application，specs/application.md〈MCP 檢查〉）。
-- 通過時記下協定版本、服務名稱、工具清單；其他類型或沒檢查過是 NULL。失敗的原因在 error。
ALTER TABLE application_deployments ADD COLUMN IF NOT EXISTS mcp_check JSONB;
