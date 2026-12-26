CREATE TABLE audit_events (
    id BIGINT PRIMARY KEY,
    actor TEXT NOT NULL,
    happened_at TIMESTAMP NOT NULL
);
