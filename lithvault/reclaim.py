from .errors import Conflict, Missing
from .identity import fingerprint, token
from .reachability import candidates


def plan(db, volumes, now):
    result = candidates(db, volumes, now)
    selected = token()
    db.execute("INSERT INTO plans VALUES(?,?,'ready')", (selected, fingerprint(result)))
    return {'id': selected, **result, 'bytes': sum(sum(row['locations'].values()) for row in result['blocks'])}


def sweep(db, volumes, selected, now):
    plan = db.execute('SELECT * FROM plans WHERE id=?', (selected,)).fetchone()
    if not plan:
        raise Missing('回收计划不存在')
    if plan['status'] == 'applied':
        return {'id': selected, 'state': 'applied'}
    result = candidates(db, volumes, now)
    if plan['basis'] != fingerprint(result):
        raise Conflict('回收对象或磁盘位置已变化，请重新预览')
    db.executemany('DELETE FROM versions WHERE id=?', [(v,) for v in result['versions']])
    for block in result['blocks']:
        key = block['digest']
        volumes.remove(key)
        db.execute('DELETE FROM blocks WHERE digest=?', (key,))
    db.execute("UPDATE plans SET status='applied' WHERE id=?", (selected,))
    return {'id': selected, 'state': 'applied', 'deleted_versions': len(result['versions']),
            'deleted_blocks': len(result['blocks'])}
