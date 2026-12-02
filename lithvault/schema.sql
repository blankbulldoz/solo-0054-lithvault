CREATE TABLE IF NOT EXISTS blocks (
    digest TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK (size > 0)
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, bytes INTEGER NOT NULL,
    signature TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS versions_key ON versions(key, id);
CREATE TABLE IF NOT EXISTS version_blocks (
    version INTEGER NOT NULL REFERENCES versions(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, digest TEXT NOT NULL REFERENCES blocks(digest),
    PRIMARY KEY(version, ordinal)
);
CREATE INDEX IF NOT EXISTS version_block_ref ON version_blocks(digest);
CREATE TABLE IF NOT EXISTS heads (
    key TEXT PRIMARY KEY, version INTEGER NOT NULL REFERENCES versions(id)
);
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY, key TEXT NOT NULL, base INTEGER NOT NULL, count INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open','published','aborted')),
    result INTEGER
);
CREATE TABLE IF NOT EXISTS upload_parts (
    upload TEXT NOT NULL REFERENCES uploads(id), ordinal INTEGER NOT NULL,
    digest TEXT NOT NULL REFERENCES blocks(digest), PRIMARY KEY(upload, ordinal)
);
CREATE INDEX IF NOT EXISTS upload_block_ref ON upload_parts(digest);
CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','retired'))
);
CREATE TABLE IF NOT EXISTS checkpoint_items (
    checkpoint INTEGER NOT NULL REFERENCES checkpoints(id), key TEXT NOT NULL,
    version INTEGER NOT NULL REFERENCES versions(id), PRIMARY KEY(checkpoint, key)
);
CREATE INDEX IF NOT EXISTS checkpoint_version ON checkpoint_items(version);
CREATE TABLE IF NOT EXISTS holds (
    checkpoint INTEGER NOT NULL REFERENCES checkpoints(id), name TEXT NOT NULL,
    PRIMARY KEY(checkpoint, name)
);
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY, basis TEXT NOT NULL, status TEXT NOT NULL,
    CHECK (status IN ('ready','applied'))
);
-- 块目录布局迁移（摘要前两位 <-> 前四位）的持久进度。
-- 盘面文件是 ground truth，这些表只记录战役状态与逐项结果，任意时刻掉电后
-- 重新扫描盘面即可幂等继续或反向切回。
CREATE TABLE IF NOT EXISTS layout_campaign (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    direction TEXT NOT NULL CHECK (direction IN ('up','down')),
    status TEXT NOT NULL CHECK (status IN ('running','completed')),
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);
CREATE TABLE IF NOT EXISTS layout_migration (
    role TEXT PRIMARY KEY,
    direction TEXT NOT NULL CHECK (direction IN ('up','down')),
    phase TEXT NOT NULL CHECK (phase IN ('pending','running','done')),
    total INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    unresolved INTEGER NOT NULL DEFAULT 0,
    peak_extra_bytes INTEGER NOT NULL DEFAULT 0,
    last_digest TEXT,
    last_action TEXT,
    started_at REAL,
    updated_at REAL NOT NULL,
    completed_at REAL
);
CREATE TABLE IF NOT EXISTS layout_migration_items (
    role TEXT NOT NULL,
    digest TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('up','down')),
    status TEXT NOT NULL CHECK (status IN ('done','unresolved')),
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (role, digest, direction)
);
CREATE INDEX IF NOT EXISTS layout_items_campaign ON layout_migration_items(direction, role, status);
CREATE TABLE IF NOT EXISTS layout_migration_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    role TEXT,
    direction TEXT,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    digest TEXT,
    message TEXT NOT NULL DEFAULT ''
);
