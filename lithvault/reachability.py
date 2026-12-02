from .undo import protected_versions


def roots(db, now):
    return {row[0] for row in db.execute('SELECT version FROM heads UNION SELECT version FROM checkpoint_items')} \
        | protected_versions(db, now)


def live_blocks(db, now):
    rooted = '(SELECT version FROM heads UNION SELECT version FROM checkpoint_items ' \
             'UNION SELECT restore_version FROM undo_grants WHERE status=? AND expires_at>?)'
    return {row[0] for row in db.execute(
        'SELECT digest FROM version_blocks WHERE version IN ' + rooted + ' UNION SELECT digest FROM upload_parts',
        ('active', int(now)))}


def candidates(db, volumes, now):
    now = int(now)
    inventory = volumes.inventory()
    versions = {row[0] for row in db.execute('SELECT id FROM versions')} - roots(db, now)
    registered = {row[0] for row in db.execute('SELECT digest FROM blocks')}
    blocks = (registered | inventory.keys()) - live_blocks(db, now)
    return {'versions': sorted(versions), 'blocks': [
        {'digest': key, 'locations': inventory.get(key, {})} for key in sorted(blocks)
    ]}
