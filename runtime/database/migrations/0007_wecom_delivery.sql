CREATE TABLE wecom_deliveries (
    message_id TEXT PRIMARY KEY,
    sender_ref TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','sending','sent','unknown')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
