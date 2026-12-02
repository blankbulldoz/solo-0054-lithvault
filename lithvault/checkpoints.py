import sqlite3

from .catalog import records
from .errors import Conflict, Missing, VaultError
from .identity import label


def list_all(db):
    return records(db.execute('SELECT c.*, (SELECT count(*) FROM checkpoint_items i WHERE i.checkpoint=c.id) AS items, '
                              '(SELECT count(*) FROM holds h WHERE h.checkpoint=c.id) AS locks, '
                              '(SELECT count(*) FROM retirement_requests r WHERE r.checkpoint=c.id) AS requests '
                              'FROM checkpoints c ORDER BY c.id DESC'))


def active(db, selected):
    row = db.execute('SELECT * FROM checkpoints WHERE id=?', (selected,)).fetchone()
    if not row:
        raise Missing('检查点不存在')
    if row['status'] != 'active':
        raise Conflict('检查点已退役')
    return dict(row)


def freeze(db, name):
    try:
        selected = db.execute("INSERT INTO checkpoints(name,status) VALUES(?,'active')", (label(name),)).lastrowid
    except sqlite3.IntegrityError as exc:
        raise Conflict('检查点名称已存在') from exc
    db.execute('INSERT INTO checkpoint_items SELECT ?, h.key, h.version FROM heads h '
               'JOIN versions v ON v.id=h.version WHERE v.deleted=0', (selected,))
    return active(db, selected)


def items(db, selected):
    active(db, selected)
    return records(db.execute('SELECT v.* FROM checkpoint_items i JOIN versions v ON v.id=i.version '
                              'WHERE i.checkpoint=? ORDER BY i.key', (selected,)))


def hold(db, selected, name, enabled):
    active(db, selected)
    name = label(name)
    if enabled:
        try:
            db.execute('INSERT INTO holds VALUES(?,?)', (selected, name))
        except sqlite3.IntegrityError as exc:
            raise Conflict('保留锁已存在') from exc
    elif db.execute('DELETE FROM holds WHERE checkpoint=? AND name=?', (selected, name)).rowcount != 1:
        raise Missing('未找到该保留锁')
    return locks(db, selected)


def locks(db, selected):
    active(db, selected)
    return [r['name'] for r in db.execute('SELECT name FROM holds WHERE checkpoint=? ORDER BY name', (selected,))]


def retire(db, selected):
    if locks(db, selected):
        raise Conflict('检查点仍有保留锁')
    db.execute("UPDATE checkpoints SET status='retired' WHERE id=?", (selected,))
    db.execute('DELETE FROM checkpoint_items WHERE checkpoint=?', (selected,))
    return {'id': selected, 'status': 'retired'}


def requests(db, selected):
    active(db, selected)
    return history(db, selected)


def history(db, selected):
    """不校验活动状态，供预览和确认读取已退役检查点此前的申请记录。"""
    return records(db.execute('SELECT initiator,reason,requested_at FROM retirement_requests '
                              'WHERE checkpoint=? ORDER BY initiator, requested_at', (selected,)))


def request_retire(db, selected, initiator, reason=None):
    active(db, selected)
    initiator = label(initiator)
    if reason is not None:
        if not isinstance(reason, str) or len(reason) > 240 or not reason.isprintable():
            raise VaultError('退役申请说明需要 0 至 240 个可显示字符')
        reason = reason.strip()
    else:
        reason = ''
    try:
        db.execute('INSERT INTO retirement_requests(checkpoint,initiator,reason) VALUES(?,?,?)',
                   (selected, initiator, reason))
    except sqlite3.IntegrityError as exc:
        raise Conflict('该检查点已有退役申请') from exc
    return {'id': selected, 'requests': requests(db, selected)}
