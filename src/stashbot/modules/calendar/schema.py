"""Calendar tables in ``stashbot.db`` (docs/plans/calendar.md §4.2)."""

from __future__ import annotations

from stashbot.core.migrations import Migration

CALENDAR_V1 = """
CREATE TABLE cal_inputs (
  id INTEGER PRIMARY KEY,
  status TEXT NOT NULL CHECK (status IN
    ('pending','batch_submitted','analyzed','analysis_failed','done','discarded')),
  source TEXT NOT NULL DEFAULT 'telegram' CHECK (source IN ('telegram','email')),
  chat_id INTEGER,
  message_ids TEXT NOT NULL DEFAULT '[]',
  received_at TEXT NOT NULL,
  caption_text TEXT,
  files TEXT NOT NULL DEFAULT '[]',
  batch_job_id INTEGER REFERENCES ai_batch_jobs(id),
  batch_key TEXT,
  analysis_attempts INTEGER NOT NULL DEFAULT 0,
  has_marks INTEGER,
  ai_warning TEXT,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX ix_cal_inputs_status ON cal_inputs(status);
CREATE INDEX ix_cal_inputs_batch ON cal_inputs(batch_job_id);

CREATE TABLE cal_review_rounds (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL,
  started_at TEXT NOT NULL,
  closed_at TEXT
);

CREATE TABLE cal_events (
  id INTEGER PRIMARY KEY,
  input_id INTEGER REFERENCES cal_inputs(id),
  status TEXT NOT NULL CHECK (status IN
    ('draft','confirmed','synced','sync_failed','deleted','undone')),
  title TEXT,
  date TEXT,
  start_time TEXT,
  end_time TEXT,
  end_date TEXT,
  location TEXT,
  notes TEXT,
  source_text TEXT,
  marked INTEGER NOT NULL DEFAULT 0,
  mark_kind TEXT,
  confidence REAL,
  warning TEXT,
  review_round_id INTEGER REFERENCES cal_review_rounds(id),
  review_number INTEGER,
  google_event_id TEXT UNIQUE,
  google_link TEXT,
  sync_attempts INTEGER NOT NULL DEFAULT 0,
  last_sync_error TEXT,
  confirmed_at TEXT,
  synced_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX ix_cal_events_status ON cal_events(status);
CREATE INDEX ix_cal_events_input ON cal_events(input_id);
CREATE INDEX ix_cal_events_round ON cal_events(review_round_id, review_number);
"""

CALENDAR_MIGRATIONS: tuple[Migration, ...] = (
    Migration("calendar", 1, "calendar inputs, event drafts, review rounds", CALENDAR_V1),
    Migration(
        "calendar",
        2,
        "inputs from e-mail: subject and sender for the card",
        "ALTER TABLE cal_inputs ADD COLUMN source_label TEXT;",
    ),
    Migration(
        "calendar",
        3,
        "target calendar per event (end_date for multi-day events exists since v1)",
        "ALTER TABLE cal_events ADD COLUMN calendar_id TEXT;",
    ),
)
