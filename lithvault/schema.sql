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

-- 旧归档兼容通道：旧方身份为 SHA-512 块摘要，新仓仍以 SHA-256 内容摘要去重。
-- 已签收的旧清单与其有序条目不可变保留，随时可追溯签收当时的块顺序。
CREATE TABLE IF NOT EXISTS legacy_manifests (
    id TEXT PRIMARY KEY,
    client_ref TEXT,
    key TEXT NOT NULL,
    algorithm TEXT NOT NULL DEFAULT 'sha512' CHECK (algorithm = 'sha512'),
    count INTEGER NOT NULL CHECK (count >= 0),
    total_bytes INTEGER NOT NULL CHECK (total_bytes >= 0),
    fingerprint TEXT NOT NULL UNIQUE,
    base_version INTEGER,
    status TEXT NOT NULL DEFAULT 'signed' CHECK (status IN ('signed','published','aborted')),
    created_at TEXT NOT NULL,
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS legacy_manifest_key ON legacy_manifests(key, id);
CREATE UNIQUE INDEX IF NOT EXISTS legacy_manifest_ref ON legacy_manifests(client_ref)
    WHERE client_ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS legacy_manifest_entries (
    manifest TEXT NOT NULL REFERENCES legacy_manifests(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    old_digest TEXT NOT NULL CHECK (length(old_digest) = 128),
    size INTEGER NOT NULL CHECK (size > 0),
    PRIMARY KEY (manifest, ordinal)
);
CREATE INDEX IF NOT EXISTS legacy_entry_old_digest ON legacy_manifest_entries(old_digest);
-- 双身份绑定：一个旧 SHA-512 摘要唯一对应新仓一个 SHA-256 内容块。
-- 这里不建到 blocks 的外键：身份映射是长期审计证据，块若作为无根内容被回收，
-- 映射行仍需保留以便追溯（凭据复验会如实报告块登记缺失）。
CREATE TABLE IF NOT EXISTS legacy_identities (
    old_digest TEXT PRIMARY KEY CHECK (length(old_digest) = 128),
    new_digest TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL CHECK (size > 0),
    first_manifest TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS legacy_receptions (
    manifest TEXT NOT NULL REFERENCES legacy_manifests(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    old_digest TEXT NOT NULL CHECK (length(old_digest) = 128),
    new_digest TEXT,
    state TEXT NOT NULL CHECK (state IN ('verified','corrupt')),
    attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (manifest, ordinal)
);
CREATE INDEX IF NOT EXISTS legacy_reception_digest ON legacy_receptions(new_digest);
-- 发布凭据：每个旧清单至多一份，发布重试原样返回。凭据包为自描述 JSON。
CREATE TABLE IF NOT EXISTS legacy_credentials (
    credential_id TEXT PRIMARY KEY,
    manifest TEXT NOT NULL UNIQUE REFERENCES legacy_manifests(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    key TEXT NOT NULL,
    package TEXT NOT NULL,
    digest TEXT NOT NULL,
    created_at TEXT NOT NULL
);
