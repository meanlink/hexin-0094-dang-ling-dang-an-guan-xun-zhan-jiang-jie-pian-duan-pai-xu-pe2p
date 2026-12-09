CREATE TABLE IF NOT EXISTS recordings (
  code TEXT PRIMARY KEY,
  gallery TEXT NOT NULL,
  subject TEXT NOT NULL,
  retired INTEGER NOT NULL DEFAULT 0 CHECK(retired IN (0,1))
);
CREATE TABLE IF NOT EXISTS takes (
  recording TEXT NOT NULL REFERENCES recordings(code),
  revision INTEGER NOT NULL CHECK(revision > 0),
  caption TEXT NOT NULL,
  seconds INTEGER NOT NULL CHECK(seconds BETWEEN 15 AND 720),
  language TEXT NOT NULL,
  transcript TEXT,
  intensity INTEGER NOT NULL CHECK(intensity BETWEEN 0 AND 5),
  observed INTEGER NOT NULL,
  expires INTEGER NOT NULL CHECK(expires > observed),
  checksum TEXT NOT NULL CHECK(length(checksum) = 64),
  PRIMARY KEY(recording, revision)
);
CREATE TABLE IF NOT EXISTS recording_heads (
  recording TEXT PRIMARY KEY REFERENCES recordings(code),
  revision INTEGER NOT NULL,
  signed INTEGER NOT NULL,
  FOREIGN KEY(recording, revision) REFERENCES takes(recording, revision)
);
