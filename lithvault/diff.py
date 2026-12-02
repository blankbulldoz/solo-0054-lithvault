from .checkpoints import items


def classification(old, new):
    if old is None:
        return 'added'
    if new is None:
        return 'removed'
    if old['id'] == new['id']:
        return 'unchanged'
    if old['signature'] == new['signature']:
        return 'republished'
    return 'changed'


def compare(db, before, after):
    old = {version['key']: version for version in items(db, before)}
    new = {version['key']: version for version in items(db, after)}
    return [{'key': key, 'kind': classification(old.get(key), new.get(key)),
             'before': old[key]['id'] if key in old else None,
             'after': new[key]['id'] if key in new else None}
            for key in sorted(old.keys() | new.keys())]
