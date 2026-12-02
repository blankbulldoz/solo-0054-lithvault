from .catalog import records
from .config import UNDO_WINDOW_SECONDS
from .errors import Conflict, Missing
from .identity import key_name, token


def issue(db, key, marker_version, restore_version, now, *, window=UNDO_WINDOW_SECONDS):
    # A newer delete marker supersedes every earlier credential for the same key.
    db.execute("UPDATE undo_grants SET status='superseded' WHERE key=? AND status='active'", (key,))
    issued_at = int(now)
    selected = token()
    db.execute('INSERT INTO undo_grants(token,key,marker_version,restore_version,issued_at,expires_at,status) '
               'VALUES(?,?,?,?,?,?,?)',
               (selected, key, marker_version, restore_version, issued_at, issued_at + window, 'active'))
    return grant(db, selected)


def grant(db, selected):
    row = db.execute('SELECT * FROM undo_grants WHERE token=?', (selected,)).fetchone()
    if not row:
        raise Missing('撤销凭据不存在')
    return dict(row)


def active(db, now, key=None):
    if key is None:
        rows = db.execute('SELECT * FROM undo_grants WHERE status=? AND expires_at>? ORDER BY expires_at DESC',
                          ('active', int(now))).fetchall()
    else:
        rows = db.execute('SELECT * FROM undo_grants WHERE key=? AND status=? AND expires_at>? ORDER BY expires_at DESC',
                          (key_name(key), 'active', int(now))).fetchall()
    return records(rows)


def protected_versions(db, now):
    # Versions backing live undo credentials are roots until the window closes.
    return {row['restore_version'] for row in db.execute(
        'SELECT restore_version FROM undo_grants WHERE status=? AND expires_at>?', ('active', int(now)))}


def spend(db, selected, now):
    row = db.execute('SELECT * FROM undo_grants WHERE token=?', (selected,)).fetchone()
    if not row:
        raise Missing('撤销凭据不存在')
    if row['status'] != 'active':
        raise Conflict('撤销凭据已使用或被更新的删除标记取代')
    if row['expires_at'] <= int(now):
        raise Conflict('撤销窗口已到期，删除标记无法撤销')
    head = db.execute('SELECT version FROM heads WHERE key=?', (row['key'],)).fetchone()
    # Credentials are bound to a marker generation: an intervening publish makes them stale.
    if not head or head['version'] != row['marker_version']:
        raise Conflict('对象头已更新，请重新选择当前版本')
    restored = db.execute('SELECT id,deleted FROM versions WHERE id=?', (row['restore_version'],)).fetchone()
    if not restored:
        raise Missing('删除前版本已不在元数据目录，无法恢复')
    if restored['deleted']:
        raise Conflict('删除前版本本身是删除标记，无法恢复为可见对象')
    db.execute('UPDATE heads SET version=? WHERE key=?', (row['restore_version'], row['key']))
    db.execute("UPDATE undo_grants SET status='spent' WHERE token=?", (selected,))
    return {'key': row['key'], 'version': row['restore_version'], 'marker_version': row['marker_version'],
            'token': selected}
