-- Season audition-receipt ranking.
-- The same receipt batch was historically registered twice: once in seconds
-- and once in minutes.  ranking_ledgers keeps both registrations as separate
-- raw copies (never merged, so counts are never doubled); ranking_receipt_rows
-- preserves every original value verbatim alongside the normalized seconds.
-- Published rankings are immutable version snapshots; ranking_current is the
-- single pointer to the version that readers must use.

CREATE TABLE IF NOT EXISTS ranking_ledgers (
  ranking_code TEXT NOT NULL DEFAULT 'NEXT-PLAYBACK',
  batch_code TEXT NOT NULL,
  registration TEXT NOT NULL CHECK(registration IN ('seconds','minutes')),
  source TEXT NOT NULL DEFAULT 'legacy',
  unit TEXT NOT NULL CHECK(unit IN ('seconds','minutes')),
  row_count INTEGER NOT NULL DEFAULT 0 CHECK(row_count >= 0),
  raw_digest TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY(batch_code, registration)
);

CREATE TABLE IF NOT EXISTS ranking_receipt_rows (
  id INTEGER PRIMARY KEY,
  ranking_code TEXT NOT NULL DEFAULT 'NEXT-PLAYBACK',
  batch_code TEXT NOT NULL,
  registration TEXT NOT NULL CHECK(registration IN ('seconds','minutes')),
  line_no INTEGER NOT NULL,
  receipt_key TEXT,
  segment TEXT NOT NULL,
  raw_value REAL NOT NULL,
  raw_value_text TEXT NOT NULL,
  unit TEXT NOT NULL CHECK(unit IN ('seconds','minutes')),
  listened_seconds REAL NOT NULL CHECK(listened_seconds >= 0),
  segment_seconds INTEGER CHECK(segment_seconds IS NULL OR segment_seconds > 0),
  listener TEXT,
  occurred_at INTEGER,
  raw_json TEXT NOT NULL,
  UNIQUE(batch_code, registration, line_no),
  FOREIGN KEY(batch_code, registration) REFERENCES ranking_ledgers(batch_code, registration)
);
CREATE INDEX IF NOT EXISTS ranking_rows_source
  ON ranking_receipt_rows(batch_code, registration, segment);
CREATE INDEX IF NOT EXISTS ranking_rows_board
  ON ranking_receipt_rows(ranking_code, batch_code, registration);
CREATE UNIQUE INDEX IF NOT EXISTS ranking_rows_receipt_key
  ON ranking_receipt_rows(batch_code, registration, receipt_key)
  WHERE receipt_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS ranking_versions (
  version INTEGER PRIMARY KEY AUTOINCREMENT,
  ranking_code TEXT NOT NULL,
  batch_code TEXT NOT NULL,
  registration TEXT NOT NULL,
  source_digest TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('draft','published')),
  receipt_count INTEGER NOT NULL CHECK(receipt_count >= 0),
  segment_count INTEGER NOT NULL CHECK(segment_count >= 0),
  idempotency_key TEXT,
  created_at INTEGER NOT NULL,
  published_at INTEGER
);
CREATE INDEX IF NOT EXISTS ranking_versions_board ON ranking_versions(ranking_code, version);

CREATE TABLE IF NOT EXISTS ranking_current (
  ranking_code TEXT PRIMARY KEY,
  version INTEGER NOT NULL REFERENCES ranking_versions(version),
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ranking_entries (
  version INTEGER NOT NULL REFERENCES ranking_versions(version) ON DELETE CASCADE,
  rank_position INTEGER NOT NULL CHECK(rank_position >= 1),
  segment TEXT NOT NULL,
  score REAL NOT NULL,
  stable_count INTEGER NOT NULL CHECK(stable_count >= 0),
  receipt_count INTEGER NOT NULL CHECK(receipt_count >= 0),
  completion_mass REAL NOT NULL,
  heard_seconds REAL NOT NULL,
  completion_rate REAL NOT NULL CHECK(completion_rate BETWEEN 0 AND 1),
  has_receipts INTEGER NOT NULL CHECK(has_receipts IN (0,1)),
  PRIMARY KEY(version, rank_position),
  UNIQUE(version, segment)
);
CREATE INDEX IF NOT EXISTS ranking_entries_segment ON ranking_entries(segment);

-- Domain-level replay idempotency: retrying a replay with the same key returns
-- the already published version instead of inserting a second rank table.
CREATE TABLE IF NOT EXISTS ranking_replay_jobs (
  replay_key TEXT PRIMARY KEY,
  ranking_code TEXT NOT NULL,
  batch_code TEXT NOT NULL,
  registration TEXT NOT NULL,
  source_digest TEXT NOT NULL,
  version INTEGER NOT NULL REFERENCES ranking_versions(version),
  created_at INTEGER NOT NULL
);
