CREATE TABLE IF NOT EXISTS listening_queues (
  ticket TEXT PRIMARY KEY,
  tour TEXT NOT NULL REFERENCES tours(code),
  alias TEXT NOT NULL REFERENCES listener_profiles(alias),
  as_of INTEGER NOT NULL,
  epoch INTEGER NOT NULL,
  profile_revision INTEGER NOT NULL,
  duration INTEGER NOT NULL CHECK(duration >= 0),
  timeline TEXT NOT NULL,
  missing TEXT NOT NULL,
  eligible_digest TEXT NOT NULL
);
