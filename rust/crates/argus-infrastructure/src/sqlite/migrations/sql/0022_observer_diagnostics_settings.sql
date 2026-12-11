CREATE TABLE observer_diagnostics_settings (
    singleton_key INTEGER PRIMARY KEY CHECK (singleton_key = 1),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    schema_revision INTEGER NOT NULL CHECK (schema_revision = 1),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

INSERT INTO observer_diagnostics_settings (singleton_key, enabled, schema_revision)
VALUES (1, 0, 1);
