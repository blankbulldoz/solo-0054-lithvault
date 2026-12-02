from .catalog import records
from .config import BLOCK_LIMIT, OBJECT_LIMIT, PART_LIMIT
from .errors import Conflict, Missing, VaultError
from .identity import digest, key_name, token
from .migration import write_prefix
from .versioning import head, write_version


def get(db, session):
    row = db.execute('SELECT * FROM uploads WHERE id=?', (session,)).fetchone()
    if not row:
        raise Missing('上传会话不存在')
    return dict(row)


def open_session(db, key, count):
    key = key_name(key)
    if type(count) is not int or not 0 <= count <= PART_LIMIT:
        raise VaultError('块数量超出范围')
    session = token()
    db.execute('INSERT INTO uploads VALUES(?,?,?,?,?,NULL)', (session, key, head(db, key), count, 'open'))
    return get(db, session)


def stage(db, volumes, session, ordinal, payload):
    row = get(db, session)
    if row['status'] != 'open':
        raise Conflict('上传会话已关闭')
    if not 0 <= ordinal < row['count'] or not 0 < len(payload) <= BLOCK_LIMIT:
        raise VaultError('块序号或大小超出会话范围')
    key = digest(payload)
    prior = db.execute('SELECT digest FROM upload_parts WHERE upload=? AND ordinal=?', (session, ordinal)).fetchone()
    if prior and prior['digest'] != key:
        raise Conflict('该位置已收到不同的内容')
    volumes.put('primary', key, payload, prefix_len=write_prefix(db, 'primary'))
    db.execute('INSERT OR IGNORE INTO blocks VALUES(?,?)', (key, len(payload)))
    db.execute('INSERT OR IGNORE INTO upload_parts VALUES(?,?,?)', (session, ordinal, key))
    return {'ordinal': ordinal, 'digest': key, 'duplicate': prior is not None}


def parts(db, session):
    return records(db.execute('SELECT p.ordinal,b.digest,b.size FROM upload_parts p JOIN blocks b USING(digest) '
                              'WHERE p.upload=? ORDER BY p.ordinal', (session,)))


def publish(db, volumes, session):
    row = get(db, session)
    if row['status'] == 'published':
        return {'version': row['result'], 'key': row['key']}
    if row['status'] != 'open' or row['base'] != head(db, row['key']):
        raise Conflict('会话已关闭或对象头已变化')
    blocks = parts(db, session)
    if row['count'] != len(blocks) or sum(b['size'] for b in blocks) > OBJECT_LIMIT:
        raise Conflict('块尚未齐备或对象超过 8 MiB')
    if any(volumes.probe('primary', b['digest']).state != 'valid' for b in {b['digest']: b for b in blocks}.values()):
        raise Conflict('暂存块已不可用，请重传后再次提交')
    version = write_version(db, row['key'], blocks)
    close(db, session, 'published', version)
    return {'version': version, 'key': row['key']}


def close(db, session, status, result=None):
    db.execute('DELETE FROM upload_parts WHERE upload=?', (session,))
    db.execute('UPDATE uploads SET status=?,result=? WHERE id=?', (status, result, session))


def abort(db, session):
    if get(db, session)['status'] == 'published':
        raise Conflict('已发布的会话不能中止')
    close(db, session, 'aborted')
    return get(db, session)
