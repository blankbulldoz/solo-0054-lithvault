def roots(db):
    return {row[0] for row in db.execute('SELECT version FROM heads UNION SELECT version FROM checkpoint_items')}


def live_blocks(db):
    return {row[0] for row in db.execute('SELECT digest FROM version_blocks WHERE version IN '
                    '(SELECT version FROM heads UNION SELECT version FROM checkpoint_items) '
                    'UNION SELECT digest FROM upload_parts '
                    'UNION SELECT r.new_digest FROM legacy_receptions r '
                    'JOIN legacy_manifests m ON m.id = r.manifest '
                    'WHERE r.state = \'verified\' AND r.new_digest IS NOT NULL '
                    'AND m.status = \'signed\'')}


def candidates(db, volumes):
    inventory = volumes.inventory()
    versions = {row[0] for row in db.execute('SELECT id FROM versions')} - roots(db)
    registered = {row[0] for row in db.execute('SELECT digest FROM blocks')}
    blocks = (registered | inventory.keys()) - live_blocks(db)
    return {'versions': sorted(versions), 'blocks': [
        {'digest': key, 'locations': inventory.get(key, {})} for key in sorted(blocks)
    ]}
