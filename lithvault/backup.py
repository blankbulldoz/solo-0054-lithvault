"""Read-only access to offline backup material.

A backup consists of ``catalog.sqlite3`` plus the two block roots
``primary/`` and ``mirror/``.  Nothing in this module writes to a backup:

* catalogs are opened through a SQLite read-only URI;
* a catalog that still carries WAL sidecars is first copied into a private
  temporary directory (and checkpointed there), so opening it cannot create
  or rewrite ``-wal`` / ``-shm`` next to the original bytes;
* block files are only opened for reading, and every probe re-hashes the
  payload before reporting it valid.
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from urllib.parse import quote

from .config import BLOCK_LIMIT
from .errors import Conflict, Missing, VaultError


ROLES = ('primary', 'mirror')
HEX = set('0123456789abcdef')


def file_digest(path):
    hasher = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def block_digest(data):
    return hashlib.sha256(data).hexdigest()


def _sidecars(path):
    return any(path.with_name(path.name + suffix).exists() for suffix in ('-wal', '-shm'))


@contextmanager
def readonly_catalog(path):
    """Yield a read-only connection to a SQLite catalog without touching it."""
    path = Path(path)
    scratch = None
    try:
        if _sidecars(path):
            scratch = tempfile.mkdtemp(prefix='lithvault-catalog-')
            target = Path(scratch) / 'catalog.sqlite3'
            for suffix in ('', '-wal', '-shm'):
                source = path.with_name(path.name + suffix)
                if source.exists():
                    shutil.copyfile(source, target.with_name(target.name + suffix))
            # Fold the copied WAL into the copy, never the original.
            with sqlite3.connect(target, isolation_level=None) as merge:
                merge.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            uri = 'file:' + quote(str(target), safe='/:') + '?mode=ro&immutable=1'
        else:
            uri = 'file:' + quote(str(path), safe='/:') + '?mode=ro&immutable=1'
        db = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA query_only=ON')
            yield db
        finally:
            db.close()
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


def catalog_digest(path):
    return file_digest(path)


class Probe:
    __slots__ = ('state', 'size', 'data', 'path')

    def __init__(self, state, size=0, data=None, path=None):
        self.state = state
        self.size = size
        self.data = data
        self.path = path

    def as_dict(self):
        return {'state': self.state, 'size': self.size}


class Backup:
    """An immutable view of one backup set."""

    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.catalog_path = self.root / 'catalog.sqlite3'
        self.roots = {role: self.root / role for role in ROLES}
        if not self.catalog_path.is_file():
            raise Missing(f'备份目录缺少 catalog.sqlite3：{self.root}')

    def catalog(self):
        return readonly_catalog(self.catalog_path)

    def catalog_sha256(self):
        return file_digest(self.catalog_path)

    def catalog_size(self):
        return self.catalog_path.stat().st_size

    def checkpoints(self, *, active_only=False):
        with self.catalog() as db:
            query = 'SELECT * FROM checkpoints'
            if active_only:
                query += " WHERE status='active'"
            query += ' ORDER BY id'
            return [dict(row) for row in db.execute(query)]

    def checkpoint(self, selected, *, active_only=True):
        if isinstance(selected, int) or (isinstance(selected, str) and selected.isdecimal()):
            clause, value = 'id=?', int(selected)
        else:
            if not isinstance(selected, str) or not selected:
                raise VaultError('需要检查点名称或编号')
            clause, value = 'name=?', selected
        with self.catalog() as db:
            row = db.execute(f'SELECT * FROM checkpoints WHERE {clause}', (value,)).fetchone()
        if not row:
            raise Missing(f'备份中没有检查点 {selected}')
        if active_only and row['status'] != 'active':
            raise Conflict(f'检查点 {row["name"]} 已退役，不能作为接管目标')
        return dict(row)

    def version_rows(self, point_id, *, scope='all'):
        """Versions in scope plus their ordered block digests."""
        if scope not in ('checkpoint', 'all'):
            raise VaultError('scope 只能是 checkpoint 或 all')
        with self.catalog() as db:
            if scope == 'checkpoint':
                rows = db.execute('SELECT v.* FROM checkpoint_items i JOIN versions v ON v.id=i.version '
                                  'WHERE i.checkpoint=? ORDER BY v.id', (point_id,))
            else:
                rows = db.execute('SELECT v.* FROM versions v ORDER BY v.id')
            versions = [dict(row) for row in rows]
            order = {}
            for version in versions:
                order[version['id']] = [row['digest'] for row in db.execute(
                    'SELECT digest FROM version_blocks WHERE version=? ORDER BY ordinal', (version['id'],))]
            for version in versions:
                version['blocks'] = order[version['id']]
            if scope == 'checkpoint':
                blocks = [dict(row) for row in db.execute(
                    'SELECT DISTINCT b.digest,b.size FROM checkpoint_items i '
                    'JOIN version_blocks r ON r.version=i.version JOIN blocks b USING(digest) '
                    'WHERE i.checkpoint=? ORDER BY b.digest', (point_id,))]
            else:
                blocks = [dict(row) for row in db.execute(
                    'SELECT DISTINCT b.digest,b.size FROM version_blocks r JOIN blocks b USING(digest) '
                    'ORDER BY b.digest')]
            registered = [dict(row) for row in db.execute(
                'SELECT b.digest,b.size FROM blocks b ORDER BY b.digest')]
        return {'versions': versions, 'blocks': blocks, 'registered': registered}

    def checkpoint_items(self, point_id):
        with self.catalog() as db:
            return [dict(row) for row in db.execute(
                'SELECT i.key, i.version, v.bytes, v.signature, v.deleted FROM checkpoint_items i '
                'JOIN versions v ON v.id=i.version WHERE i.checkpoint=? ORDER BY i.key', (point_id,))]

    def checkpoint_items_all(self):
        with self.catalog() as db:
            return [dict(row) for row in db.execute(
                'SELECT i.checkpoint, i.key, i.version FROM checkpoint_items i '
                'JOIN checkpoints c ON c.id=i.checkpoint WHERE c.status=\'active\' '
                'ORDER BY i.checkpoint, i.key')]

    def checkpoint_digests(self, point_id):
        with self.catalog() as db:
            return {row['digest'] for row in db.execute(
                'SELECT DISTINCT r.digest FROM checkpoint_items i JOIN version_blocks r ON r.version=i.version '
                'WHERE i.checkpoint=?', (point_id,))}

    def block_sizes(self):
        with self.catalog() as db:
            return {row['digest']: row['size'] for row in db.execute('SELECT digest,size FROM blocks')}

    def heads(self):
        with self.catalog() as db:
            return [dict(row) for row in db.execute(
                'SELECT h.key, h.version, v.signature, v.deleted, v.bytes FROM heads h '
                'JOIN versions v ON v.id=h.version ORDER BY h.key')]

    def counters(self):
        with self.catalog() as db:
            return {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                    for table in ('uploads', 'plans', 'versions', 'blocks', 'checkpoints', 'holds')}

    def rows_for_rebuild(self):
        """Every metadata row needed to reconstruct the catalog, in FK order."""
        with self.catalog() as db:
            return {
                'blocks': [dict(row) for row in db.execute('SELECT digest,size FROM blocks ORDER BY digest')],
                'versions': [dict(row) for row in db.execute('SELECT * FROM versions ORDER BY id')],
                'version_blocks': [dict(row) for row in db.execute(
                    'SELECT version,ordinal,digest FROM version_blocks ORDER BY version,ordinal')],
                'heads': [dict(row) for row in db.execute('SELECT key,version FROM heads ORDER BY key')],
                'checkpoints': [dict(row) for row in db.execute('SELECT * FROM checkpoints ORDER BY id')],
                'checkpoint_items': [dict(row) for row in db.execute(
                    'SELECT checkpoint,key,version FROM checkpoint_items ORDER BY checkpoint,key')],
                'holds': [dict(row) for row in db.execute(
                    'SELECT checkpoint,name FROM holds ORDER BY checkpoint,name')],
            }

    # -- block roots ------------------------------------------------------

    def path(self, role, key):
        return self.roots[role] / key[:2] / key

    def probe(self, role, key):
        path = self.path(role, key)
        try:
            with path.open('rb') as stream:
                size = os.fstat(stream.fileno()).st_size
                data = stream.read(BLOCK_LIMIT + 1)
        except FileNotFoundError:
            return Probe('missing', path=path)
        except OSError:
            return Probe('unreadable', path=path)
        if size > BLOCK_LIMIT or len(data) != size or block_digest(data) != key:
            return Probe('corrupt', size, path=path)
        return Probe('valid', size, data=data, path=path)

    def probe_meta(self, role, key):
        """Same states as probe() but never keeps the payload in memory."""
        path = self.path(role, key)
        try:
            with path.open('rb') as stream:
                size = os.fstat(stream.fileno()).st_size
                hasher = hashlib.sha256()
                total = 0
                for chunk in iter(lambda: stream.read(256 * 1024), b''):
                    hasher.update(chunk)
                    total += len(chunk)
        except FileNotFoundError:
            return Probe('missing', path=path)
        except OSError:
            return Probe('unreadable', path=path)
        if size > BLOCK_LIMIT or total != size or hasher.hexdigest() != key:
            return Probe('corrupt', size, path=path)
        return Probe('valid', size, path=path)

    def inventory(self):
        """All shape-valid block files keyed by digest."""
        found = {}
        for role, root in self.roots.items():
            if not root.is_dir():
                continue
            for file in root.glob('*/*'):
                if len(file.name) != 64 or not set(file.name) <= HEX:
                    continue
                if file.parent.name != file.name[:2] or not file.is_file():
                    continue
                probe = self.probe(role, file.name)
                entry = found.setdefault(file.name, {'paths': {}, 'states': {}})
                entry['paths'][role] = str(file)
                entry['states'][role] = probe.state
                entry.setdefault('bytes', probe.size)
        return found

    def block_files(self):
        paths = []
        for role, root in self.roots.items():
            if root.is_dir():
                for file in root.glob('*/*'):
                    if file.is_file() and len(file.name) == 64 and set(file.name) <= HEX \
                            and file.parent.name == file.name[:2]:
                        paths.append((role, file.name, file.stat().st_size, str(file)))
        return sorted(paths)

    def tree_hash(self):
        """Stable content hash of every file in the backup directory."""
        hasher = hashlib.sha256()
        paths = sorted(path for path in self.root.rglob('*') if path.is_file())
        for path in paths:
            relative = path.relative_to(self.root).as_posix()
            hasher.update(relative.encode('utf-8') + b'\0')
            hasher.update(str(path.stat().st_size).encode() + b'\0')
            hasher.update(bytes.fromhex(file_digest(path)))
        return {'files': len(paths), 'sha256': hasher.hexdigest()}
