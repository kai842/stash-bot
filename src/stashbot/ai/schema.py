"""Shared AI tables in ``stashbot.db`` (``ai_batch_jobs``, ``ai_usage``).

They used to belong to the finance migrations (finance v1, v3, v4). The ``ai`` group runs after
all module migrations and only creates what is missing:

* a database with finance: finance v1–v4 created the tables already → nothing to do;
* a database without finance (e.g. only calendar): the tables are created here in the final
  shape (finance v1 + v3 ``request_keys`` + v4 ``module``).

Limitation: enabling finance later on such a database would fail in finance v1 (the table exists
already). Not relevant in practice – finance is enabled from the start – and it fails loudly.
"""

from __future__ import annotations

from stashbot.core.migrations import Migration

AI_V1 = """
CREATE TABLE IF NOT EXISTS ai_batch_jobs (
  id INTEGER PRIMARY KEY,
  provider TEXT NOT NULL DEFAULT 'gemini',
  mode TEXT NOT NULL CHECK (mode IN ('batch','sync')),
  display_name TEXT NOT NULL UNIQUE,
  remote_name TEXT UNIQUE,
  model TEXT NOT NULL,
  state TEXT NOT NULL,
  request_count INTEGER NOT NULL,
  input_file TEXT,
  result_file TEXT,
  created_at TEXT NOT NULL,
  submitted_at TEXT,
  completed_at TEXT,
  ingested_at TEXT,
  poll_count INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  request_keys TEXT,
  module TEXT NOT NULL DEFAULT 'finance'
);
CREATE INDEX IF NOT EXISTS ix_ai_batch_jobs_module ON ai_batch_jobs(module, mode, state);

CREATE TABLE IF NOT EXISTS ai_usage (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  module TEXT NOT NULL,
  purpose TEXT NOT NULL,
  model TEXT NOT NULL,
  batch_job_id INTEGER,
  receipt_id INTEGER,
  input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL,
  thinking_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd_micros INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ai_usage_at ON ai_usage(at);
"""

AI_MIGRATIONS: tuple[Migration, ...] = (
    Migration("ai", 1, "shared AI tables (adopted from finance if present)", AI_V1),
)
