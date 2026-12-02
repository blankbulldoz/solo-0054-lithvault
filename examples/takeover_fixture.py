"""Build two real backup sets (older, fresh) from the lithvault engine.

The fixture models the field report:

* the older set is a complete snapshot taken at an earlier freeze;
* the fresh set is a later snapshot - ``A`` gained a version and ``C`` was
  deleted, so the same key changed version between the two sets;
* the fresh *primary* root lost two block copies when the copy job was
  interrupted;
* one lost block (``TAIL``) still exists in the older backup (free to restore
  locally), the other (``NEW``) only survives, verifiable, on the fresh
  *mirror* root (would have to cross the wire within the window budget).

Run with one argument (fixture root); prints a manifest of digests, versions
and points.
"""
from __future__ import annotations

import json
from pathlib import Path
import argparse
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lithvault import checkpoints, placement, uploads, versioning
from lithvault.config import Layout
from lithvault.identity import digest
from lithvault.store import Store

A = '测绘/北岭.bin'
B = '铸造/蓝晶.bin'
C = '测绘/旧轨.bin'

SHARED = b'basalt' * 700   # 4200 B, shared by A and B in both generations
OLD = b'copper' * 250      # 1500 B, older generation only
NEW = b'slate' * 350       # 1750 B, newer generation only
TAIL = b'quartz' * 300     # 1800 B, shared tail, survives only in the older set
LOOSE = b'grit' * 190      # 1140 B, staged but aborted


def _publish(db, volumes, key, pieces):
    session = uploads.open_session(db, key, len(pieces))
    for index, block in enumerate(pieces):
        uploads.stage(db, volumes, session['id'], index, block)
    return uploads.publish(db, volumes, session['id'])['version']


def _snapshot(source, target):
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source / 'catalog.sqlite3', target / 'catalog.sqlite3')
    for role in ('primary', 'mirror'):
        if (target / role).exists():
            shutil.rmtree(target / role)
        if (source / role).exists():
            shutil.copytree(source / role, target / role)


def make(root, *, mirror_holds_tail=False):
    """Create the two backup sets; return their manifest.

    ``mirror_holds_tail=False`` leaves TAIL only in the older set (the default
    field shape: one lost block is shared, the other is mirror-only).
    ``True`` keeps TAIL on the fresh mirror as well, which makes both lost
    blocks wire-only - the larger-budget variant.
    """
    root = Path(root).expanduser().resolve()
    shutil.rmtree(root, ignore_errors=True)
    live = root / 'live'
    store = Store(Layout.at(live))
    with store.catalog.session(write=True) as db:
        a = _publish(db, store.volumes, A, [SHARED, OLD, SHARED])
        b = _publish(db, store.volumes, B, [SHARED, TAIL])
        c = _publish(db, store.volumes, C, [OLD])
        older_point = checkpoints.freeze(db, '冬季归档')['id']
        placement.mirror(db, store.volumes, older_point)
        # A non-frozen open session protects a shared block; drop it here so
        # the fixture metadata stays small and deterministic.
        session = uploads.open_session(db, A, 1)
        uploads.stage(db, store.volumes, session['id'], 0, LOOSE)
        uploads.abort(db, session['id'])
    older = root / 'older'
    _snapshot(live, older)

    with store.catalog.session(write=True) as db:
        later = _publish(db, store.volumes, A, [SHARED, NEW])
        b2 = _publish(db, store.volumes, B, [SHARED, TAIL])
        versioning.remove(db, C, c)
        fresh_point = checkpoints.freeze(db, '换盘之前')['id']
        extra_point = checkpoints.freeze(db, '副本校验')['id']   # shares blocks with fresh
        placement.mirror(db, store.volumes, fresh_point)
        placement.mirror(db, store.volumes, extra_point)
    fresh = root / 'fresh'
    _snapshot(live, fresh)

    # Field damage to the newer backup's primary root: NEW and TAIL were never
    # copied there.  With the default shape TAIL still exists in the older
    # set (free local restore) while NEW survives only on the fresh mirror.
    for key in (digest(NEW), digest(TAIL)):
        (fresh / 'primary' / key[:2] / key).unlink(missing_ok=True)
    if mirror_holds_tail:
        # Both lost blocks are mirror-only: the whole recovery point must cross
        # the wire within budget.  NEW already survives on the fresh mirror;
        # TAIL is copied there from the older backup.
        source = older / 'primary' / (tail := digest(TAIL))[:2] / tail
        target = fresh / 'mirror' / tail[:2] / tail
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    else:
        tail = digest(TAIL)
        (fresh / 'mirror' / tail[:2] / tail).unlink(missing_ok=True)

    manifest = {
        'root': str(root),
        'keys': {'A': A, 'B': B, 'C': C},
        'versions': {'A_old': a, 'B_old': b, 'C_old': c, 'A_new': later, 'B_new': b2},
        'points': {'older': older_point, 'fresh': fresh_point, 'extra': extra_point},
        'blocks': {'shared': digest(SHARED), 'old': digest(OLD), 'new': digest(NEW),
                   'tail': digest(TAIL), 'loose': digest(LOOSE)},
        'sizes': {'shared': len(SHARED), 'old': len(OLD), 'new': len(NEW),
                  'tail': len(TAIL), 'loose': len(LOOSE)},
        'damage': {'fresh_primary_missing': [digest(NEW), digest(TAIL)],
                   'fresh_mirror_only': [digest(NEW)] + ([digest(TAIL)] if mirror_holds_tail else [])},
        'mirror_holds_tail': mirror_holds_tail,
    }
    (root / 'fixture.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='生成两套真实备份用于接管演练')
    parser.add_argument('root', nargs='?', default='/tmp/lithvault-fixture')
    parser.add_argument('--mirror-holds-tail', action='store_true')
    arguments = parser.parse_args()
    print(json.dumps(make(arguments.root, mirror_holds_tail=arguments.mirror_holds_tail),
                     ensure_ascii=False, indent=2))
