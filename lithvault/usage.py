from .reachability import live_blocks
from .versioning import current


def measure(db, volumes):
    inventory = volumes.inventory()
    live = live_blocks(db)
    layout_usage = volumes.layout_usage()
    return {
        'head_bytes': sum(row['bytes'] for row in current(db)),
        'retained_block_bytes': sum(size for key, size in db.execute('SELECT digest,size FROM blocks') if key in live),
        # 物理字节按盘上真实文件计数：同一摘要在新旧目录各有一份时两份都算。
        'physical_bytes': {role: sum(copies.get(role, 0) for copies in inventory.values()) for role in volumes.roots},
        'layout_bytes': {
            role: {
                'legacy': layout_usage[role]['legacy']['bytes'],
                'new': layout_usage[role]['new']['bytes'],
                'legacy_files': layout_usage[role]['legacy']['files'],
                'new_files': layout_usage[role]['new']['files'],
            }
            for role in volumes.roots
        },
        'unrooted_physical_bytes': sum(sum(copies.values()) for key, copies in inventory.items() if key not in live),
    }
