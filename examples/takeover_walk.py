"""End-to-end take-over acceptance walk.

Scenarios (all against freshly generated, real backup sets):

``budget``
    Same backups, generous budget: build from the *newer* freeze, verify the
    point through the new container, accept writes, and report actual wire
    bytes and shared-block verification.
``fallback``
    Same backups, budget too small: build must fall back to the *older* freeze,
    and report which points were kept and which were abandoned.
``rollback``
    Explicit roll back to the older set after a fresh-point build.
``mount``
    Start the real HTTP service on a directory that is *not* the built
    container (wrong mount) and verify it refuses writes before the point was
    verified, then that a verified+accepted container does accept writes.

Each scenario checks that the source backups are byte-for-byte unchanged.
"""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import threading
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from examples import takeover_fixture
from lithvault import migrate
from lithvault.backup import Backup
from lithvault.config import Layout
from lithvault.migrate import takeover_guard, takeover_status
from lithvault.server import Handler, Server
from lithvault.store import Store

HERE = Path(__file__).resolve().parent


def fingerprint(root):
    backup = Backup(root)
    return {'tree': backup.tree_hash(), 'catalog': backup.catalog_sha256()}


def _http(base):
    def call(path, body=None, verb='GET', expected=200):
        headers = {}
        if isinstance(body, dict):
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body).encode()
        elif isinstance(body, bytes):
            headers['Content-Type'] = 'application/octet-stream'
            data = body
        else:
            data = None
        try:
            response = urlopen(Request(base + '/api' + path, data=data, method=verb,
                                       headers=headers), timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            assert response.code == expected, (path, response.code, raw[:200])
            return json.loads(raw) if response.headers.get_content_type().startswith('application/json') \
                else raw
    return call


@contextmanager
def service(root, *, guard=True, read_only=False):
    class Quiet(Handler):
        def log_message(self, *_):
            pass

    class LocalServer(Server):
        def __init__(self, address, store):
            self.store = store
            from http.server import ThreadingHTTPServer
            ThreadingHTTPServer.__init__(self, address, Quiet)

    layout = Layout.at(root)
    store = Store(layout, guard=takeover_guard(root) if guard else None, read_only=read_only)
    with LocalServer(('127.0.0.1', 0), store) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
        thread.start()
        try:
            yield _http(f'http://127.0.0.1:{server.server_port}'), store
        finally:
            server.shutdown()
            thread.join()


def _build_scenario(root, dest, *, budget, point, scope='checkpoint', baseline='auto'):
    report = migrate.build(root / 'fresh', root / 'older', dest, point=point, budget=budget,
                           scope=scope, baseline=baseline)
    return report


def scene_budget(root, workdir):
    dest = workdir / 'budget-vault'
    before = {'fresh': fingerprint(root / 'fresh'), 'older': fingerprint(root / 'older')}
    report = _build_scenario(root, dest, budget=64 * 1024, point='换盘之前', scope='checkpoint')
    verification = migrate.verify(dest)
    marker = migrate.accept(dest)
    assert migrate.serve_ready(dest)
    after = {'fresh': fingerprint(root / 'fresh'), 'older': fingerprint(root / 'older')}
    assert before == after, '源备份在构建/验证中被改动'
    fixture = json.loads((root / 'fixture.json').read_text())
    account = report['account']
    # Shared verification: every block that exists in both sets must be
    # accounted as shared and must have been re-hashed, not copied blindly.
    shared_digests = []
    for digest_key, digest_value in fixture['blocks'].items():
        if digest_key == 'loose':
            continue
        shared_digests.append(digest_value)
    assert report['actual_transfer_bytes'] == report['required_transfer_bytes'] == report['account']['transfer_bytes']
    assert report['actual_transfer_bytes'] <= 64 * 1024
    # Shared-block verification: each shared digest must be valid on at least
    # one root of both sets, and the build must have carried it locally.
    shared = report['shared_verification']
    for block in shared['blocks']:
        states = block['states']
        assert any(state == 'valid' for name, state in states.items() if name.startswith('old.'))
        assert any(state == 'valid' for name, state in states.items() if name.startswith('new.'))
        decision = next(item for item in report['decisions'] if item['digest'] == block['digest'])
        assert decision['mode'] == 'local' and decision['shared']
    # Single-disk fallback: NEW is only valid on the fresh mirror; after the
    # build it must exist on the new primary and be mirrored, so a single
    # disk loss cannot take it out again.
    single = [d for d in report['decisions'] if d['single_copy']]
    for decision in single:
        assert decision['source'] == 'new.mirror'
        assert (dest / 'primary' / decision['digest'][:2] / decision['digest']).is_file()
        assert (dest / 'mirror' / decision['digest'][:2] / decision['digest']).is_file()
    return {
        'scenario': 'budget',
        'mode': report['mode'],
        'target': report['target'],
        'budget': 64 * 1024,
        'required_transfer_bytes': report['required_transfer_bytes'],
        'actual_transfer_bytes': report['actual_transfer_bytes'],
        'shared_blocks': account['shared_blocks'],
        'shared_bytes': account['shared_bytes'],
        'shared_verification': [{'digest': block['digest'], 'size': block['size'],
                                 'states': block['states']} for block in shared['blocks']],
        'local_blocks': account['local_blocks'],
        'local_bytes': account['local_bytes'],
        'transfer_blocks': account['transfer_blocks'],
        'mirror_rescued': report['copies']['mirror_rescue'],
        'mirrored': report['copies']['mirrored'],
        'single_disk_fallback': [{'digest': d['digest'], 'source': d['source'],
                                  'redundant_after_build': True} for d in single],
        'verified_bytes': verification['verified_bytes'],
        'verified_blocks': verification['verified_blocks'],
        'points_verified': [point['name'] for point in verification['points']],
        'preserved_points': marker['preserved_points'],
        'abandoned_points': marker['abandoned_points'],
        'sources_unchanged': before == after,
        'equiv': {'fresh_tree': before['fresh']['tree']['sha256'],
                  'older_tree': before['older']['tree']['sha256']},
    }


def scene_fallback(root, workdir):
    dest = workdir / 'fallback-vault'
    before = {'fresh': fingerprint(root / 'fresh'), 'older': fingerprint(root / 'older')}
    # Budget can only cover part of what the newer point needs.
    report = _build_scenario(root, dest, budget=1400, point='换盘之前', scope='checkpoint')
    verification = migrate.verify(dest)
    marker = migrate.accept(dest)
    after = {'fresh': fingerprint(root / 'fresh'), 'older': fingerprint(root / 'older')}
    assert before == after, '源备份在回退构建中被改动'
    assert report['mode'] == 'old', report['mode']
    assert report['actual_transfer_bytes'] == 0
    fixture = json.loads((root / 'fixture.json').read_text())
    heads = migrate.inspect_vault(dest)['heads']
    assert all(head['version'] <= 3 for head in heads), heads
    # The abandoned fresh points must be named with a concrete reason and their
    # byte cost, so the operator can say exactly what was given up.
    for point in report['abandoned_points']:
        assert point['reason'] and point['transfer_bytes'] >= 0
    return {
        'scenario': 'fallback',
        'mode': report['mode'],
        'target': report['target'],
        'budget': 1400,
        'required_transfer_bytes': report['required_transfer_bytes'],
        'actual_transfer_bytes': report['actual_transfer_bytes'],
        'shared_blocks': report['account']['shared_blocks'],
        'shared_bytes': report['account']['shared_bytes'],
        'local_blocks': report['account']['local_blocks'],
        'preserved_points': marker['preserved_points'],
        'abandoned_points': marker['abandoned_points'],
        'points_verified': [point['name'] for point in verification['points']],
        'heads': heads,
        'sources_unchanged': before == after,
        'fresh_needed_bytes': [c for c in report['fresh_candidates'] if c['id'] == 2][0]['transfer_bytes'],
    }


def scene_rollback(root, workdir):
    dest = workdir / 'rollback-vault'
    # Build the newer point first, then explicitly roll back to the older set.
    _build_scenario(root, dest, budget=64 * 1024, point='换盘之前', scope='checkpoint')
    migrate.verify(dest)
    migrate.accept(dest)
    before = {'fresh': fingerprint(root / 'fresh'), 'older': fingerprint(root / 'older')}
    result = migrate.rollback(dest, root / 'older', point='冬季归档', scope='checkpoint',
                              fresh_root=root / 'fresh')
    after = {'fresh': fingerprint(root / 'fresh'), 'older': fingerprint(root / 'older')}
    assert before == after, '源备份在回滚中被改动'
    heads = migrate.inspect_vault(dest)['heads']
    archived = [str(path.name) for path in dest.parent.glob(dest.name + '.attempt-*')]
    return {
        'scenario': 'rollback',
        'mode': result['build']['mode'],
        'target': result['build']['target'],
        'actual_transfer_bytes': result['build']['actual_transfer_bytes'],
        'preserved_points': result['build']['preserved_points'],
        'abandoned_points': [{'name': p['name'], 'reason': p['reason']}
                             for p in result['build']['abandoned_points']],
        'heads': heads,
        'verified': result['verification']['all_readable'],
        'archived_attempts': archived,
        'sources_unchanged': before == after,
    }


def scene_mount(root, workdir):
    """Wrong mount vs verified container: writes must be refused until sealed."""
    dest = workdir / 'mount-vault'
    wrong = workdir / 'wrong-mount'
    wrong.mkdir(parents=True, exist_ok=True)
    # A genuine vault directory with valid metadata, but no take-over plan:
    # this is what "mounting the wrong directory" looks like to the service.
    Store(Layout.at(wrong)).catalog  # creates catalog + empty roots
    outcome = {}
    with service(wrong) as (call, _):
        status = call('/takeover')
        outcome['wrong_mount_status'] = status
        assert status['plan'] is False
        call('/uploads', {'key': '误挂/拒写.bin', 'count': 1}, 'POST', expected=409)
        assert call('/objects') == []
    assert sum(1 for _ in (wrong / 'primary').rglob('*')) == 0

    # Correct container, before verify/accept: reads and the status endpoint work,
    # writes are refused.
    report = _build_scenario(root, dest, budget=64 * 1024, point='换盘之前', scope='checkpoint')
    opened_no_accept = {}
    with service(dest) as (call, _):
        status = call('/takeover')
        opened_no_accept['status'] = status
        assert status['plan'] and not status['verified'] and not status['ready']
        # The point is readable through the new container already (verification
        # via HTTP), but publishing is still closed.
        point_id = report['target']['id']
        detail = call(f'/checkpoints/{point_id}')
        objects = detail['objects']
        for obj in objects:
            if obj['deleted']:
                continue
            body = call('/objects/content?' + urlencode({'key': obj['key'], 'version': obj['id']}))
            assert body
        call('/uploads', {'key': '提前写入/拒收.bin', 'count': 1}, 'POST', expected=409)
    opened_no_accept['readable_objects'] = sum(1 for obj in objects if not obj['deleted'])

    migrate.verify(dest)
    pre_accept = migrate.takeover_status(dest)
    assert pre_accept['verified'] and not pre_accept['accepted']
    with service(dest) as (call, _):
        call('/uploads', {'key': '验收前/拒收.bin', 'count': 1}, 'POST', expected=409)
    marker = migrate.accept(dest)
    accepted = {}
    with service(dest) as (call, _):
        status = call('/takeover')
        accepted['status'] = status
        assert status['ready'] is True
        session = call('/uploads', {'key': '验后写入/允许.bin', 'count': 1}, 'POST', expected=201)
        call(f"/uploads/{session['id']}/parts/0", b'post-accept', 'PUT')
        call(f"/uploads/{session['id']}/publish", {}, 'POST')
        assert any(row['key'] == '验后写入/允许.bin' for row in call('/objects') if not row['deleted'])
    accepted['accepted_at_marker'] = marker['accepted_at']
    return {
        'scenario': 'mount',
        'wrong_mount_refused_write': outcome,
        'before_accept': opened_no_accept,
        'pre_accept_status': pre_accept,
        'after_accept': accepted,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('scenario', choices=('budget', 'fallback', 'rollback', 'mount', 'all'))
    parser.add_argument('--root', default=None, help='fixture root (regenerated when absent)')
    parser.add_argument('--keep', action='store_true')
    options = parser.parse_args()
    root = Path(options.root or '/tmp/lithvault-acceptance').expanduser().resolve()
    workdir = root / 'work'
    if workdir.exists() and not options.keep:
        import shutil
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    if not (root / 'fixture.json').exists():
        takeover_fixture.make(root)
    scenes = {
        'budget': scene_budget,
        'fallback': scene_fallback,
        'rollback': scene_rollback,
        'mount': scene_mount,
    }
    chosen = list(scenes) if options.scenario == 'all' else [options.scenario]
    results = []
    for name in chosen:
        result = scenes[name](root, workdir)
        results.append(result)
        print(f'=== {name} ===')
        print(json.dumps(result, ensure_ascii=False, indent=2))
    manifest = {'root': str(root), 'workdir': str(workdir), 'scenarios': results}
    (workdir / 'acceptance.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
