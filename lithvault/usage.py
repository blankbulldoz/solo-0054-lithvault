from .reachability import live_blocks
from .versioning import current


def measure(db, volumes, now):
    inventory = volumes.inventory()
    live = live_blocks(db, now)
    return {
        'head_bytes': sum(row['bytes'] for row in current(db)),
        'retained_block_bytes': sum(size for key, size in db.execute('SELECT digest,size FROM blocks') if key in live),
        'physical_bytes': {role: sum(copies.get(role, 0) for copies in inventory.values()) for role in volumes.roots},
        'unrooted_physical_bytes': sum(sum(copies.values()) for key, copies in inventory.items() if key not in live),
    }
