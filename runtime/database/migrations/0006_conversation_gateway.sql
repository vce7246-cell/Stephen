CREATE TABLE conversation_sessions (
    channel TEXT NOT NULL,
    conversation_ref TEXT NOT NULL,
    sender_ref TEXT NOT NULL,
    user_ref TEXT NOT NULL,
    harness_session_ref TEXT NOT NULL UNIQUE REFERENCES harness_sessions(session_id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel, conversation_ref, sender_ref)
);

CREATE TABLE conversation_messages (
    channel TEXT NOT NULL,
    sender_ref TEXT NOT NULL,
    message_id TEXT NOT NULL,
    conversation_ref TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing','completed')),
    response_json TEXT CHECK (response_json IS NULL OR json_valid(response_json)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel, sender_ref, message_id),
    FOREIGN KEY (channel, conversation_ref, sender_ref)
        REFERENCES conversation_sessions(channel, conversation_ref, sender_ref)
);
