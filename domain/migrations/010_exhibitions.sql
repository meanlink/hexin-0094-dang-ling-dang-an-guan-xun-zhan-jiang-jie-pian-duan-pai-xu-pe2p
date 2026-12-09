CREATE TABLE IF NOT EXISTS tours (
  code TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  published INTEGER NOT NULL DEFAULT 0,
  opens INTEGER NOT NULL,
  closes INTEGER NOT NULL CHECK(closes > opens),
  epoch INTEGER NOT NULL DEFAULT 0 CHECK(epoch >= 0)
);
CREATE TABLE IF NOT EXISTS galleries (
  tour TEXT NOT NULL REFERENCES tours(code),
  gallery TEXT NOT NULL,
  required INTEGER NOT NULL CHECK(required IN (0,1)),
  emphasis INTEGER NOT NULL CHECK(emphasis BETWEEN 1 AND 5),
  starts INTEGER NOT NULL,
  stops INTEGER NOT NULL CHECK(stops > starts),
  PRIMARY KEY(tour, gallery)
);
CREATE TABLE IF NOT EXISTS gallery_closures (
  notice TEXT PRIMARY KEY,
  tour TEXT NOT NULL REFERENCES tours(code),
  gallery TEXT NOT NULL,
  begins INTEGER NOT NULL,
  until INTEGER NOT NULL CHECK(until > begins),
  message TEXT NOT NULL,
  FOREIGN KEY(tour, gallery) REFERENCES galleries(tour, gallery)
);
CREATE INDEX IF NOT EXISTS gallery_closure_window ON gallery_closures(tour,gallery,begins,until);
