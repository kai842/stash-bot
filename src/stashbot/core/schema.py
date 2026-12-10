"""Core tables in ``stashbot.db`` (PLAN.md §4.1)."""

from __future__ import annotations

from stashbot.core.migrations import Migration

CORE_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        module="core",
        version=1,
        description="chat state, bot messages, scheduled deletions, jobs, web sessions",
        sql="""
CREATE TABLE chat_state (
  chat_id INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('mode', 'await_input')),
  module TEXT NOT NULL,
  action TEXT,
  ref_id INTEGER,
  payload TEXT,
  expires_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, kind)
);

CREATE TABLE bot_messages (
  chat_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  module TEXT NOT NULL,
  kind TEXT NOT NULL,
  ref_id INTEGER,
  created_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX ix_bot_messages_ref ON bot_messages(module, kind, ref_id);

CREATE TABLE scheduled_deletions (
  chat_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  delete_after TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX ix_scheduled_deletions_due ON scheduled_deletions(delete_after);

CREATE TABLE job_runs (
  job TEXT PRIMARY KEY,
  last_started_at TEXT,
  last_finished_at TEXT,
  last_status TEXT,
  last_error TEXT,
  payload TEXT
);

CREATE TABLE web_sessions (
  id_hash TEXT PRIMARY KEY,
  csrf_token TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  user_agent TEXT
);

CREATE TABLE auth_attempts (
  scope TEXT NOT NULL,
  client TEXT NOT NULL,
  at TEXT NOT NULL,
  success INTEGER NOT NULL
);
CREATE INDEX ix_auth_attempts ON auth_attempts(scope, client, at);
""",
    ),
    Migration(
        module="core",
        version=2,
        description="mode picker: intake items waiting for the user's choice",
        sql="""
CREATE TABLE intake_pending (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL,
  message_ids TEXT NOT NULL,
  card_message_id INTEGER,
  item_json TEXT,
  status TEXT NOT NULL CHECK (status IN ('open', 'chosen', 'discarded')),
  chosen_module TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT,
  CHECK (status = 'open' OR item_json IS NULL)
);
CREATE INDEX ix_intake_pending_open ON intake_pending(status, chat_id);
""",
    ),
    Migration(
        module="core",
        version=3,
        description="e-mail intake: one row per fetched mail (idempotent polling)",
        sql="""
CREATE TABLE email_messages (
  id INTEGER PRIMARY KEY,
  message_id TEXT NOT NULL UNIQUE,
  uidvalidity INTEGER NOT NULL,
  uid INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('processing', 'done', 'rejected', 'failed')),
  reason TEXT,
  pending_id INTEGER,
  raw_stored INTEGER NOT NULL DEFAULT 0,
  received_at TEXT NOT NULL,
  processed_at TEXT,
  moved_at TEXT
);
CREATE INDEX ix_email_messages_uid ON email_messages(uidvalidity, uid);
CREATE INDEX ix_email_messages_pending ON email_messages(pending_id);
""",
    ),
)
