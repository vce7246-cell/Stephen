ALTER TABLE wecom_deliveries ADD COLUMN error_stage TEXT CHECK(error_stage IN ('gettoken','send','record_sent','other'));
ALTER TABLE wecom_deliveries ADD COLUMN error_category TEXT CHECK(error_category IN ('transport','rejected','invalid_response','other'));
ALTER TABLE wecom_deliveries ADD COLUMN error_code INTEGER CHECK(error_code BETWEEN 0 AND 999999);
