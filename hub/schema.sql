-- Ciurma hub schema (ARCHITECTURE.md §3.4). Idempotent: safe to run at every startup.
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS sessions (
  id            TEXT PRIMARY KEY,                -- uuid4
  name          TEXT NOT NULL,
  machine       TEXT NOT NULL,
  capabilities  TEXT,                            -- JSON array, opaque to the hub
  status        TEXT NOT NULL DEFAULT 'active',  -- active | stale
  last_seen     TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  UNIQUE(name, machine)                          -- register_session idempotency key
);
CREATE TABLE IF NOT EXISTS tasks (
  id                TEXT PRIMARY KEY,            -- 'T-' || zero-padded counter; opaque everywhere
  title             TEXT NOT NULL,
  description       TEXT NOT NULL,
  files_hint        TEXT,                        -- JSON array of path prefixes (advisory)
  priority          INTEGER NOT NULL DEFAULT 0,
  depends_on        TEXT,                        -- JSON array of task ids
  state             TEXT NOT NULL DEFAULT 'open',-- open | claimed | done | archived
  owner_session_id  TEXT REFERENCES sessions(id),
  lease_expires_at  TEXT,
  branch            TEXT,
  summary           TEXT,
  verified          INTEGER,                     -- nullable bool, advisory (Q2)
  verification_note TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
  id          INTEGER PRIMARY KEY,
  task_id     TEXT NOT NULL REFERENCES tasks(id),
  session_id  TEXT NOT NULL REFERENCES sessions(id),
  note        TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS file_locks (
  id          INTEGER PRIMARY KEY,
  path_prefix TEXT NOT NULL,                     -- repo-relative, normalized (see norm())
  session_id  TEXT NOT NULL REFERENCES sessions(id),
  task_id     TEXT NOT NULL REFERENCES tasks(id),
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id           INTEGER PRIMARY KEY,
  from_session TEXT NOT NULL REFERENCES sessions(id),
  to_session   TEXT NOT NULL,                    -- session NAME or '*' (resolved at send)
  body         TEXT NOT NULL,
  read_at      TEXT,
  created_at   TEXT NOT NULL
);
-- One-row counter table for minting task ids inside the creating transaction.
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta (k, v) VALUES ('task_seq', 0);
