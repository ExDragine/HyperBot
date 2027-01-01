"""SQLite schema shared by the Harness ledger and the offline migration."""

LEDGER_SCHEMA = (
    """
        CREATE TABLE IF NOT EXISTS qq_spend (
            key TEXT PRIMARY KEY, usd TEXT NOT NULL, tokens INTEGER NOT NULL,
            requests INTEGER NOT NULL, unpriced INTEGER NOT NULL, expires REAL
        )
    """,
    "CREATE INDEX IF NOT EXISTS ix_qq_spend_expiry ON qq_spend(expires)",
    """
        CREATE TABLE IF NOT EXISTS qq_spend_receipt (
            key TEXT NOT NULL REFERENCES qq_spend(key) ON DELETE CASCADE,
            token TEXT NOT NULL, PRIMARY KEY (key, token)
        ) WITHOUT ROWID
    """,
)
