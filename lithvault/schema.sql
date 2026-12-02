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
CREATE TABLE IF NOT EXISTS publish_groups (
    id TEXT PRIMARY KEY,
    name TEXT,
    status TEXT NOT NULL CHECK (status IN ('open','published','aborted')),
    receipt TEXT
);
CREATE TABLE IF NOT EXISTS group_members (
    group_id TEXT NOT NULL REFERENCES publish_groups(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    upload TEXT NOT NULL REFERENCES uploads(id),
    key TEXT NOT NULL,
    base INTEGER NOT NULL,
    PRIMARY KEY (group_id, ordinal),
    UNIQUE (group_id, upload),
    UNIQUE (upload)
);
CREATE INDEX IF NOT EXISTS group_member_group ON group_members(group_id, ordinal);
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
