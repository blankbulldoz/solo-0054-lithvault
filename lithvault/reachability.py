def roots(db):
    return {row[0] for row in db.execute('SELECT version FROM heads UNION SELECT version FROM checkpoint_items')}


def live_blocks(db):
    return {row[0] for row in db.execute('SELECT digest FROM version_blocks WHERE version IN '
                    '(SELECT version FROM heads UNION SELECT version FROM checkpoint_items) '
                    'UNION SELECT digest FROM upload_parts')}


def snapshot(db):
    """Catalog rows that determine reclaim candidates, as sorted lists for handover."""
    return {
        'heads': [list(row) for row in db.execute('SELECT key,version FROM heads ORDER BY key')],
        'checkpoints': [list(row) for row in
                        db.execute('SELECT checkpoint,key,version FROM checkpoint_items ORDER BY checkpoint,key')],
        'uploads': [list(row) for row in
                    db.execute('SELECT upload,ordinal,digest FROM upload_parts ORDER BY upload,ordinal')],
        'versions': [list(row) for row in db.execute('SELECT id,key,bytes,deleted FROM versions ORDER BY id')],
        'version_blocks': [list(row) for row in
                           db.execute('SELECT version,ordinal,digest FROM version_blocks ORDER BY version,ordinal')],
        'blocks': [list(row) for row in db.execute('SELECT digest,size FROM blocks ORDER BY digest')],
    }


def replay(catalog, inventory):
    """Recompute reclaim candidates from catalog rows and a disk inventory."""
    rooted = {row[1] for row in catalog['heads']} | {row[2] for row in catalog['checkpoints']}
    live = {row[2] for row in catalog['version_blocks'] if row[0] in rooted} | {row[2] for row in catalog['uploads']}
    versions = {row[0] for row in catalog['versions']} - rooted
    registered = {row[0] for row in catalog['blocks']}
    blocks = (registered | inventory.keys()) - live
    return {'versions': sorted(versions), 'blocks': [
        {'digest': key, 'locations': inventory.get(key, {})} for key in sorted(blocks)
    ]}


def candidates(db, volumes):
    return replay(snapshot(db), volumes.inventory())
