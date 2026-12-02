from .checkpoints import items
from .placement import closure
from .versioning import blocks_for


def inspect(db, volumes, selected):
    observations = {}
    for block in closure(db, selected):
        key = block['digest']
        locations = {role: volumes.probe(role, key).state for role in volumes.roots}
        valid = sum(state == 'valid' for state in locations.values())
        observations[key] = {'digest': key, **locations, 'valid_copies': valid, 'size': block['size']}
    objects = []
    for version in items(db, selected):
        counts = [observations[b['digest']]['valid_copies'] for b in blocks_for(db, version['id'])]
        copies = min(counts, default=2)
        objects.append({'key': version['key'], 'version': version['id'], 'readable': copies > 0, 'copies': copies})
    return {'blocks': list(observations.values()), 'objects': objects}
