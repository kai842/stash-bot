"""Finance tables in ``stashbot.db`` (PLAN.md §4.2)."""

from __future__ import annotations

from stashbot.core.migrations import Migration

_NOW = "strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')"

# (name, applies_to, keep_file, icon, color, sort_order)
SEED_CATEGORIES: tuple[tuple[str, str, int, str, str, int], ...] = (
    ("Lebensmittel", "expense", 0, "🛒", "#16a34a", 10),
    ("Drogerie", "expense", 0, "🧴", "#0ea5e9", 20),
    ("Restaurant & Café", "expense", 0, "🍽️", "#f97316", 30),
    ("Mobilität", "expense", 0, "🚆", "#6366f1", 40),
    ("Wohnen", "expense", 0, "🏠", "#a855f7", 50),
    ("Haushalt", "expense", 0, "🧹", "#14b8a6", 60),
    ("Kleidung", "expense", 0, "👕", "#ec4899", 70),
    ("Gesundheit", "expense", 0, "💊", "#ef4444", 80),
    ("Freizeit", "expense", 0, "🎟️", "#eab308", 90),
    ("Abos & Software", "expense", 0, "🔁", "#64748b", 100),
    ("Versicherung", "expense", 0, "🛡️", "#0f766e", 110),
    ("Geschenke", "expense", 0, "🎁", "#db2777", 120),
    ("Technik", "expense", 1, "💻", "#2563eb", 130),
    ("Garantie", "expense", 1, "🧾", "#7c3aed", 140),
    ("Steuer", "both", 1, "📑", "#b45309", 150),
    ("Sonstiges", "expense", 0, "📦", "#78716c", 900),
    ("Gehalt", "income", 0, "💼", "#15803d", 200),
    ("Erstattung", "income", 0, "↩️", "#0891b2", 210),
    ("Sonstige Einnahme", "income", 0, "💰", "#65a30d", 290),
)


def _seed_sql() -> str:
    def q(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"

    rows = ",\n".join(
        f"  ({q(n)}, {q(a)}, {k}, {q(i)}, {q(c)}, {o}, {_NOW})"
        for n, a, k, i, c, o in SEED_CATEGORIES
    )
    return (
        "INSERT INTO categories (name, applies_to, keep_file, icon, color, sort_order,"
        f" created_at) VALUES\n{rows};\n"
        "INSERT INTO accounts (name, currency, is_default, created_at)"
        f" VALUES ('Hauptkonto', 'EUR', 1, {_NOW});\n"
    )


FINANCE_V1 = """
CREATE TABLE accounts (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  currency TEXT NOT NULL DEFAULT 'EUR',
  is_default INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE categories (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL COLLATE NOCASE UNIQUE,
  applies_to TEXT NOT NULL DEFAULT 'expense' CHECK (applies_to IN ('expense','income','both')),
  keep_file INTEGER NOT NULL DEFAULT 0,
  is_fixed_default INTEGER NOT NULL DEFAULT 0,
  color TEXT,
  icon TEXT,
  sort_order INTEGER NOT NULL DEFAULT 500,
  archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE recurring_rules (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  type TEXT NOT NULL CHECK (type IN ('expense','income','transfer')),
  amount_cents INTEGER,
  currency TEXT NOT NULL DEFAULT 'EUR',
  category_id INTEGER REFERENCES categories(id),
  account_id INTEGER REFERENCES accounts(id),
  rrule TEXT NOT NULL,
  start_date TEXT NOT NULL,
  end_date TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE ai_batch_jobs (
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
  error TEXT
);

CREATE TABLE review_rounds (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL,
  started_at TEXT NOT NULL,
  closed_at TEXT
);

CREATE TABLE receipts (
  id INTEGER PRIMARY KEY,
  status TEXT NOT NULL CHECK (status IN
    ('pending','batch_submitted','awaiting_review','analysis_failed','confirmed','discarded')),
  source TEXT NOT NULL DEFAULT 'telegram' CHECK (source IN ('telegram','manual','email')),
  kind TEXT NOT NULL CHECK (kind IN ('photo','document','text')),
  chat_id INTEGER,
  message_id INTEGER,
  media_group_id TEXT,
  received_at TEXT NOT NULL,
  caption_text TEXT,
  content_sha256 TEXT,
  type TEXT NOT NULL DEFAULT 'expense' CHECK (type IN ('expense','income','transfer')),
  type_set_by_user INTEGER NOT NULL DEFAULT 0,
  category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  category_set_by_user INTEGER NOT NULL DEFAULT 0,
  category_later INTEGER NOT NULL DEFAULT 0,
  keep_file_override INTEGER,
  amount_cents INTEGER CHECK (amount_cents IS NULL OR amount_cents >= 0),
  amount_set_by_user INTEGER NOT NULL DEFAULT 0,
  currency TEXT,
  original_amount_minor INTEGER,
  original_currency TEXT,
  transaction_date TEXT,
  merchant_or_party TEXT,
  short_title TEXT,
  ai_notes TEXT,
  user_notes TEXT,
  document_kind TEXT,
  suggested_category TEXT,
  confidence REAL,
  confidence_warning TEXT,
  ai_raw_json TEXT,
  batch_job_id INTEGER REFERENCES ai_batch_jobs(id),
  batch_key TEXT,
  analysis_attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  review_round_id INTEGER REFERENCES review_rounds(id),
  review_number INTEGER,
  transaction_id INTEGER REFERENCES transactions(id),
  confirmed_at TEXT,
  discarded_at TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX ix_receipts_status ON receipts(status);
CREATE INDEX ix_receipts_sha ON receipts(content_sha256);
CREATE INDEX ix_receipts_batch ON receipts(batch_job_id);

CREATE TABLE transactions (
  id INTEGER PRIMARY KEY,
  type TEXT NOT NULL CHECK (type IN ('expense','income','transfer')),
  status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed','projected')),
  amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
  currency TEXT NOT NULL DEFAULT 'EUR',
  original_amount_minor INTEGER,
  original_currency TEXT,
  transaction_date TEXT NOT NULL,
  merchant_or_party TEXT,
  short_title TEXT NOT NULL,
  notes TEXT,
  ai_notes TEXT,
  category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  account_id INTEGER REFERENCES accounts(id),
  transfer_account_id INTEGER REFERENCES accounts(id),
  source TEXT NOT NULL CHECK (source IN ('telegram','manual','email','recurring','bank_import')),
  source_receipt_id INTEGER REFERENCES receipts(id),
  recurring_rule_id INTEGER REFERENCES recurring_rules(id),
  is_fixed INTEGER NOT NULL DEFAULT 0,
  external_ref TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX ix_tx_date ON transactions(transaction_date);
CREATE INDEX ix_tx_cat ON transactions(category_id, transaction_date);

CREATE VIRTUAL TABLE transactions_fts USING fts5(
  merchant_or_party, short_title, ai_notes, notes,
  content='transactions', content_rowid='id',
  tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER transactions_fts_ai AFTER INSERT ON transactions BEGIN
  INSERT INTO transactions_fts (rowid, merchant_or_party, short_title, ai_notes, notes)
  VALUES (new.id, new.merchant_or_party, new.short_title, new.ai_notes, new.notes);
END;
CREATE TRIGGER transactions_fts_ad AFTER DELETE ON transactions BEGIN
  INSERT INTO transactions_fts (transactions_fts, rowid, merchant_or_party, short_title,
    ai_notes, notes)
  VALUES ('delete', old.id, old.merchant_or_party, old.short_title, old.ai_notes, old.notes);
END;
CREATE TRIGGER transactions_fts_au AFTER UPDATE ON transactions BEGIN
  INSERT INTO transactions_fts (transactions_fts, rowid, merchant_or_party, short_title,
    ai_notes, notes)
  VALUES ('delete', old.id, old.merchant_or_party, old.short_title, old.ai_notes, old.notes);
  INSERT INTO transactions_fts (rowid, merchant_or_party, short_title, ai_notes, notes)
  VALUES (new.id, new.merchant_or_party, new.short_title, new.ai_notes, new.notes);
END;

CREATE TABLE attachments (
  id INTEGER PRIMARY KEY,
  receipt_id INTEGER REFERENCES receipts(id) ON DELETE SET NULL,
  transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
  storage TEXT NOT NULL CHECK (storage IN ('inbox','archive','deleted')),
  file_path TEXT,
  mime TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  original_name TEXT,
  created_at TEXT NOT NULL,
  archived_at TEXT,
  file_deleted_at TEXT
);
CREATE INDEX ix_attachments_receipt ON attachments(receipt_id);
CREATE INDEX ix_attachments_tx ON attachments(transaction_id);

CREATE TABLE ai_usage (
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
CREATE INDEX ix_ai_usage_at ON ai_usage(at);
"""

FINANCE_MIGRATIONS: tuple[Migration, ...] = (
    Migration("finance", 1, "finance schema", FINANCE_V1),
    Migration("finance", 2, "seed categories and default account", _seed_sql()),
    Migration(
        "finance",
        3,
        "batch request order for result matching",
        "ALTER TABLE ai_batch_jobs ADD COLUMN request_keys TEXT;",
    ),
    Migration(
        "finance",
        4,
        "AI batch jobs per module (shared runner in stashbot.ai)",
        """
ALTER TABLE ai_batch_jobs ADD COLUMN module TEXT NOT NULL DEFAULT 'finance';
CREATE INDEX ix_ai_batch_jobs_module ON ai_batch_jobs(module, mode, state);
""",
    ),
    Migration(
        "finance",
        5,
        "receipts from e-mail: subject and sender for the card",
        "ALTER TABLE receipts ADD COLUMN source_label TEXT;",
    ),
    Migration(
        "finance",
        6,
        "voice messages: kind stays 'document', this flag marks the audio",
        "ALTER TABLE receipts ADD COLUMN audio INTEGER NOT NULL DEFAULT 0;",
    ),
    Migration(
        "finance",
        7,
        "tax marks on receipts and transactions (yearly ZIP export)",
        """
ALTER TABLE receipts ADD COLUMN tax_tag TEXT;
ALTER TABLE transactions ADD COLUMN tax_tag TEXT;
CREATE INDEX ix_tx_tax ON transactions(tax_tag, transaction_date) WHERE tax_tag IS NOT NULL;
""",
    ),
)
