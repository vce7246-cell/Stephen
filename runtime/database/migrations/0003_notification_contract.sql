CREATE TABLE notification_intents (
    notification_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    automation_grant_id TEXT NOT NULL REFERENCES automation_grants(grant_id),
    contract_version TEXT NOT NULL CHECK(contract_version = '1.0'),
    deduplication_key TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    created_at TEXT NOT NULL
);

CREATE TABLE delivery_receipts (
    notification_id TEXT PRIMARY KEY REFERENCES notification_deliveries(notification_id),
    contract_version TEXT NOT NULL CHECK(contract_version = '1.0'),
    status TEXT NOT NULL CHECK(status IN ('delivered','failed','rate_limited','unknown')),
    effect_certainty TEXT NOT NULL CHECK(effect_certainty IN ('no_effect','observed','unknown')),
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    created_at TEXT NOT NULL
);

ALTER TABLE notification_deliveries ADD COLUMN intent_id TEXT REFERENCES notification_intents(notification_id);
ALTER TABLE notification_deliveries ADD COLUMN effect_certainty TEXT CHECK(effect_certainty IN ('no_effect','observed','unknown'));
ALTER TABLE notification_deliveries ADD COLUMN retry_after_at TEXT;

INSERT INTO notification_intents
    (notification_id,run_id,automation_grant_id,contract_version,deduplication_key,payload_json,created_at)
SELECT d.notification_id,d.run_id,d.automation_grant_id,'1.0',d.deduplication_key,
       json_object(
           'contract_version','1.0','notification_id',d.notification_id,
           'source_workflow_run_id',d.run_id,'automation_grant_id',d.automation_grant_id,
           'user_ref',g.user_ref,'type','legacy-mock-notification',
           'priority',d.priority,'title',d.title,'action_refs',json_array(),
           'data_classification',d.data_classification,
           'preferred_channels',json_array(d.channel),
           'deduplication_key',d.deduplication_key,'requires_acknowledgement',json('false')
       ),d.created_at
FROM notification_deliveries d JOIN automation_grants g ON g.grant_id=d.automation_grant_id;

UPDATE notification_deliveries SET intent_id=notification_id;

INSERT INTO delivery_receipts
    (notification_id,contract_version,status,effect_certainty,payload_json,created_at)
SELECT notification_id,'1.0',
       CASE WHEN status='delivered' THEN 'delivered' ELSE 'unknown' END,
       CASE WHEN status='delivered' THEN 'observed' ELSE 'unknown' END,
       json_object(
           'contract_version','1.0','notification_id',notification_id,
           'channel',channel,
           'status',CASE WHEN status='delivered' THEN 'delivered' ELSE 'unknown' END,
           'observed_at',COALESCE(sent_at,updated_at),
           'effect_certainty',CASE WHEN status='delivered' THEN 'observed' ELSE 'unknown' END,
           'provider_receipt_ref',CASE WHEN status='delivered' THEN provider_receipt_ref ELSE NULL END
       ),updated_at
FROM notification_deliveries WHERE status IN ('delivered','unknown','sending');

UPDATE notification_deliveries SET effect_certainty='observed' WHERE status='delivered';
UPDATE notification_deliveries SET effect_certainty='unknown' WHERE status IN ('unknown','sending');
