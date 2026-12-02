from .catalog import records
from .checkpoints import active
from .errors import Unavailable, VaultError
from .identity import block_id
from .migration import write_prefix


def closure(db, selected):
    active(db, selected)
    return records(db.execute('SELECT DISTINCT b.digest,b.size FROM checkpoint_items i '
                              'JOIN version_blocks r ON r.version=i.version JOIN blocks b USING(digest) '
                              'WHERE i.checkpoint=? ORDER BY b.digest', (selected,)))


def mirror(db, volumes, selected):
    results = []
    for block in closure(db, selected):
        key = block['digest']
        target = volumes.probe('mirror', key)
        source = volumes.probe('primary', key) if target.state != 'valid' else None
        if target.state == 'valid':
            state = 'present'
        elif source.state == 'valid':
            volumes.put('mirror', key, source.data, prefix_len=write_prefix(db, 'mirror'))
            state = 'copied'
        else:
            state = 'unavailable'
        results.append({'digest': key, 'size': block['size'], 'state': state})
    return results


def heal(db, volumes, key, target):
    key = block_id(key)
    if target not in volumes.roots or not db.execute('SELECT 1 FROM blocks WHERE digest=?', (key,)).fetchone():
        raise VaultError('镜像位置或块摘要未登记')
    if volumes.probe(target, key).state == 'valid':
        return {'state': 'present', 'target': target}
    source = 'mirror' if target == 'primary' else 'primary'
    probe = volumes.probe(source, key)
    if probe.state != 'valid':
        raise Unavailable('没有可信来源，无法修复')
    volumes.put(target, key, probe.data, prefix_len=write_prefix(db, target))
    return {'state': 'healed', 'target': target, 'source': source}
