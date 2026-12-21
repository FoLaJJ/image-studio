PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','user')), points INTEGER NOT NULL DEFAULT 0 CHECK(points >= 0),
    banned INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL,
    permissions TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS limits (
    bucket TEXT PRIMARY KEY, started INTEGER NOT NULL, hits INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), amount INTEGER NOT NULL,
    balance INTEGER NOT NULL, reason TEXT NOT NULL, actor INTEGER REFERENCES users(id), created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_user ON ledger(user_id, id DESC);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, protocol TEXT NOT NULL, base_url TEXT NOT NULL, api_key TEXT NOT NULL,
    auth TEXT NOT NULL, model TEXT NOT NULL, cost INTEGER NOT NULL, edit TEXT NOT NULL, params TEXT NOT NULL,
    active INTEGER NOT NULL, capability TEXT NOT NULL DEFAULT '',
    resolution_rates TEXT NOT NULL DEFAULT '{}', cached_input_rate INTEGER, image_input_rate INTEGER
);
CREATE TABLE IF NOT EXISTS examples (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, image TEXT, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS rewards (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, trigger TEXT NOT NULL, period TEXT NOT NULL,
    points INTEGER NOT NULL, active INTEGER NOT NULL,
    starts_on TEXT, ends_on TEXT
);
CREATE TABLE IF NOT EXISTS claims (
    user_id INTEGER NOT NULL REFERENCES users(id), reward_id INTEGER NOT NULL,
    period TEXT NOT NULL, PRIMARY KEY(user_id,reward_id,period)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO settings VALUES ('retention', '30');
CREATE TABLE IF NOT EXISTS model_cache (
    cache_key TEXT PRIMARY KEY, models TEXT NOT NULL, fetched INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), channel_id INTEGER NOT NULL,
    model_label TEXT NOT NULL, mode TEXT NOT NULL, prompt TEXT NOT NULL, cost INTEGER NOT NULL,
    status TEXT NOT NULL, created INTEGER NOT NULL, finished INTEGER, retain INTEGER NOT NULL, expires INTEGER,
    image TEXT, temporary INTEGER NOT NULL DEFAULT 0, error TEXT, removed INTEGER NOT NULL DEFAULT 0,
    model_id TEXT NOT NULL DEFAULT '', protocol TEXT NOT NULL DEFAULT '', size TEXT NOT NULL DEFAULT 'auto',
    cached_input_tokens INTEGER, image_input_tokens INTEGER, reference_image TEXT
);
CREATE INDEX IF NOT EXISTS jobs_user ON jobs(user_id, created DESC);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created);
CREATE TABLE IF NOT EXISTS moderation_rules (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, terms TEXT NOT NULL, action TEXT NOT NULL, active INTEGER NOT NULL,
    penalty INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS moderation_events (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    rule_name TEXT NOT NULL, action TEXT NOT NULL, created INTEGER NOT NULL,
    penalty INTEGER NOT NULL DEFAULT 0
);
