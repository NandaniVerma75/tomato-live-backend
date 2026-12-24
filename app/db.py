"""Persistence, atomic transactions, spatial index, durable dispatch queue."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
  id TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('customer','restaurant','rider','admin')),
  lat REAL, lng REAL, capacity INTEGER NOT NULL DEFAULT 0 CHECK(capacity >= 0)
);
CREATE TABLE IF NOT EXISTS riders (
  rid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE REFERENCES actors(id),
  lat REAL NOT NULL, lng REAL NOT NULL, last_seen REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS rider_geo USING rtree(rid, min_lat, max_lat, min_lng, max_lng);
CREATE TRIGGER IF NOT EXISTS rider_geo_insert AFTER INSERT ON riders BEGIN
  INSERT INTO rider_geo VALUES (new.rid,new.lat,new.lat,new.lng,new.lng);
END;
CREATE TRIGGER IF NOT EXISTS rider_geo_update AFTER UPDATE OF lat,lng ON riders BEGIN
  UPDATE rider_geo SET min_lat=new.lat,max_lat=new.lat,min_lng=new.lng,max_lng=new.lng WHERE rid=new.rid;
END;
CREATE TRIGGER IF NOT EXISTS rider_geo_delete AFTER DELETE ON riders BEGIN
  DELETE FROM rider_geo WHERE rid=old.rid;
END;
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES actors(id),
  restaurant_id TEXT NOT NULL REFERENCES actors(id),
  status TEXT NOT NULL CHECK(status IN ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
  total_minor INTEGER NOT NULL CHECK(total_minor > 0), paid INTEGER NOT NULL DEFAULT 0,
  pickup_lat REAL NOT NULL, pickup_lng REAL NOT NULL, drop_lat REAL NOT NULL, drop_lng REAL NOT NULL,
  items TEXT NOT NULL, rider_id TEXT REFERENCES actors(id),
  created_at REAL NOT NULL, updated_at REAL NOT NULL, ready_at REAL, assigned_at REAL,
  idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL,
  UNIQUE(customer_id,idempotency_key)
);
CREATE INDEX IF NOT EXISTS order_rider_status ON orders(rider_id,status);
CREATE INDEX IF NOT EXISTS order_restaurant_status ON orders(restaurant_id,status);
CREATE TABLE IF NOT EXISTS offers (
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), rider_id TEXT NOT NULL REFERENCES actors(id),
  state TEXT NOT NULL CHECK(state IN ('PENDING','ACCEPTED','EXPIRED','CANCELLED')),
  created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer ON offers(order_id) WHERE state='PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer ON offers(order_id) WHERE state='ACCEPTED';
CREATE INDEX IF NOT EXISTS offers_rider_pending ON offers(rider_id,state,expires_at);
CREATE INDEX IF NOT EXISTS offers_order_state ON offers(order_id,state,created_at);
CREATE TABLE IF NOT EXISTS dispatch_jobs (
  order_id TEXT PRIMARY KEY REFERENCES orders(id), run_at REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS dispatch_due ON dispatch_jobs(run_at);
CREATE TABLE IF NOT EXISTS payment_events (
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), amount_minor INTEGER NOT NULL,
  received_at REAL NOT NULL, body_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL REFERENCES orders(id),
  kind TEXT NOT NULL, payload TEXT NOT NULL, at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS order_event_seq ON order_events(order_id,seq);
"""

class Database:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)

    def connect(self):
        c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def initialize(self):
        with self.read() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)

    @contextmanager
    def read(self):
        c = self.connect()
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def write(self):
        # A single database-level write lock spans selection AND mutation.
        # Other writers cannot reserve the same capacity concurrently.
        with self.read() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
                c.commit()
            except BaseException:
                c.rollback()
                raise
