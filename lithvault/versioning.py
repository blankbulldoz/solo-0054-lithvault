from . import undo
from .catalog import records
from .errors import Conflict, Missing
from .identity import fingerprint, key_name


def head(db, key):
    row = db.execute('SELECT version FROM heads WHERE key=?', (key,)).fetchone()
    return row['version'] if row else 0


def write_version(db, key, blocks, *, deleted=False):
    total = sum(row['size'] for row in blocks)
    signature = fingerprint([(row['digest'], row['size']) for row in blocks])
    version = db.execute('INSERT INTO versions(key,bytes,signature,deleted) VALUES(?,?,?,?)',
                         (key, total, signature, int(deleted))).lastrowid
    db.executemany('INSERT INTO version_blocks VALUES(?,?,?)',
                   [(version, index, block['digest']) for index, block in enumerate(blocks)])
    db.execute('INSERT INTO heads VALUES(?,?) ON CONFLICT(key) DO UPDATE SET version=excluded.version', (key, version))
    return version


def remove(db, key, expected, now):
    key = key_name(key)
    current = version(db, key)
    if current['id'] != expected:
        raise Conflict('对象头已更新，请重新选择')
    marker = write_version(db, key, [], deleted=True)
    credential = undo.issue(db, key, marker, expected, now)
    return {'version': marker, 'key': key, 'undo': credential}


def version(db, key, selected=None):
    row = db.execute('SELECT * FROM versions WHERE id=? AND key=?',
                     (head(db, key) if selected is None else selected, key)).fetchone()
    if not row or row['deleted']:
        raise Missing('没有可读对象版本')
    return dict(row)


def blocks_for(db, selected):
    return records(db.execute('SELECT b.digest,b.size FROM version_blocks r JOIN blocks b USING(digest) '
                              'WHERE r.version=? ORDER BY r.ordinal', (selected,)))


def history(db, key):
    return records(db.execute('SELECT * FROM versions WHERE key=? ORDER BY id DESC', (key_name(key),)))


def current(db):
    return records(db.execute('SELECT v.* FROM heads h JOIN versions v ON h.version=v.id ORDER BY v.key'))
