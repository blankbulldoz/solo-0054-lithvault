CREATE TABLE IF NOT EXISTS blocks (
    digest TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK (size > 0)
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, bytes INTEGER NOT NULL,
    signature TEXT NOT NULL, content TEXT, deleted INTEGER NOT NULL DEFAULT 0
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
CREATE TABLE IF NOT EXISTS retirement_requests (
    checkpoint INTEGER NOT NULL REFERENCES checkpoints(id),
    initiator TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
    requested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(checkpoint, initiator)
);
CREATE TABLE IF NOT EXISTS merge_previews (
    id TEXT PRIMARY KEY, name TEXT NOT NULL,
    base INTEGER NOT NULL REFERENCES checkpoints(id),
    left INTEGER NOT NULL REFERENCES checkpoints(id),
    right INTEGER NOT NULL REFERENCES checkpoints(id),
    basis TEXT NOT NULL, sources TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', origin INTEGER REFERENCES checkpoints(id),
    created_by TEXT NOT NULL DEFAULT '值班员', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    confirmed_by TEXT, applied_at TEXT,
    CHECK (status IN ('open','applied','expired'))
);
CREATE TABLE IF NOT EXISTS merge_items (
    preview TEXT NOT NULL REFERENCES merge_previews(id) ON DELETE CASCADE,
    key TEXT NOT NULL, category TEXT NOT NULL, conflict_kind TEXT,
    details TEXT NOT NULL, resolution TEXT, chosen_side TEXT,
    chosen_version INTEGER, reason TEXT,
    PRIMARY KEY(preview, key)
);
CREATE INDEX IF NOT EXISTS merge_item_version ON merge_items(chosen_version);


