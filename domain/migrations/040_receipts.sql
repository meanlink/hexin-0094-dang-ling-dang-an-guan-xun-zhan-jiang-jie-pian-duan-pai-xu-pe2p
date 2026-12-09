CREATE TABLE IF NOT EXISTS listening_receipts (
  ticket TEXT NOT NULL REFERENCES listening_queues(ticket),
  position INTEGER NOT NULL CHECK(position >= 0),
  recording TEXT NOT NULL,
  revision INTEGER NOT NULL,
  device TEXT NOT NULL,
  heard INTEGER NOT NULL,
  offered_at INTEGER NOT NULL,
  PRIMARY KEY(ticket, position),
  FOREIGN KEY(recording, revision) REFERENCES takes(recording, revision)
);
CREATE INDEX IF NOT EXISTS listening_device_history ON listening_receipts(device, heard);
CREATE TABLE IF NOT EXISTS playback_abandonments (
  ticket TEXT PRIMARY KEY REFERENCES listening_queues(ticket),
  device TEXT NOT NULL,
  noted INTEGER NOT NULL,
  reason TEXT NOT NULL
);
