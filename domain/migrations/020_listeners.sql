CREATE TABLE IF NOT EXISTS listener_profiles (
  alias TEXT PRIMARY KEY,
  revision INTEGER NOT NULL CHECK(revision > 0),
  language TEXT NOT NULL,
  transcripts INTEGER NOT NULL CHECK(transcripts IN (0,1)),
  intensity INTEGER NOT NULL CHECK(intensity BETWEEN 0 AND 5),
  budget INTEGER NOT NULL CHECK(budget BETWEEN 30 AND 2400),
  consent_until INTEGER NOT NULL,
  revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1))
);
CREATE TABLE IF NOT EXISTS listener_interests (
  alias TEXT NOT NULL REFERENCES listener_profiles(alias) ON DELETE CASCADE,
  subject TEXT NOT NULL,
  weight INTEGER NOT NULL CHECK(weight BETWEEN 1 AND 5),
  PRIMARY KEY(alias, subject)
);
CREATE TABLE IF NOT EXISTS consent_receipts (
  alias TEXT NOT NULL REFERENCES listener_profiles(alias),
  revision INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('granted','withdrawn')),
  consent_until INTEGER NOT NULL,
  PRIMARY KEY(alias,revision)
);
CREATE INDEX IF NOT EXISTS consent_expiration ON listener_profiles(consent_until) WHERE revoked=0;
