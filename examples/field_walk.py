"""Exercise the HTTP entry points against real temporary block files."""
import argparse
from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lithvault import checkpoints, delta, reads
from lithvault.config import Layout
from lithvault.identity import digest
from lithvault.server import Handler, Server
from lithvault.store import Store

A = '测绘/北岭.bin'
B = '铸造/蓝晶.bin'
C = '测绘/旧轨.bin'
SHARED = b'basalt' * 700
OLD = b'copper' * 250
NEW = b'slate' * 350
TAIL = b'quartz' * 300
LOOSE = b'grit' * 190


def client(base):
    def call(path, body=None, *, verb='GET', expected=200):
        headers = {}
        if isinstance(body, dict):
            headers['Content-Type'] = 'application/json'
            body = json.dumps(body).encode()
        try:
            response = urlopen(Request(base + '/api' + path, data=body, method=verb, headers=headers), timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            assert response.code == expected, (path, response.code, raw[:200])
            return json.loads(raw) if response.headers.get_content_type() == 'application/json' else raw
    return call


def post(call, path, body=None, expected=200):
    return call(path, body, verb='POST', expected=expected)


def open_upload(call, key, count):
    return post(call, '/uploads', {'key': key, 'count': count}, 201)['id']


def stage(call, session, index, data, expected=200):
    return call(f'/uploads/{session}/parts/{index}', data, verb='PUT', expected=expected)


def publish(call, key, pieces):
    session = open_upload(call, key, len(pieces))
    for index, block in reversed(list(enumerate(pieces))):
        stage(call, session, index, block)
    return post(call, f'/uploads/{session}/publish')['version']


def freeze(call, name):
    return post(call, '/checkpoints', {'name': name}, 201)['id']


def read(call, key, expected=200, **options):
    return call('/objects/content?' + urlencode({'key': key, **options}), expected=expected)


def remove(call, key, version, expected=200):
    return post(call, '/objects/remove', {'key': key, 'version': version}, expected)


def seed(call):
    a = publish(call, A, [SHARED, OLD, SHARED])
    b = publish(call, B, [SHARED, TAIL])
    c = publish(call, C, [OLD])
    before = freeze(call, '冬季归档')
    post(call, f'/checkpoints/{before}/mirror')
    later = publish(call, A, [SHARED, NEW])
    b2 = publish(call, B, [SHARED, TAIL])
    remove(call, C, c)
    after = freeze(call, '换盘之前')
    return a, b, c, before, later, b2, after


@contextmanager
def local_vault():
    class Quiet(Handler):
        def log_message(self, *_):
            pass

    class LocalServer(Server):
        def __init__(self, address, store):
            self.store = store
            from http.server import ThreadingHTTPServer
            ThreadingHTTPServer.__init__(self, address, Quiet)

    with TemporaryDirectory(prefix='lithvault-walk-') as root:
        store = Store(Layout.at(root))
        with LocalServer(('127.0.0.1', 0), store) as server:
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
            thread.start()
            try:
                yield client(f'http://127.0.0.1:{server.server_port}'), store.volumes
            finally:
                server.shutdown()
                thread.join()


def exercise_delta(call, volumes):
    """两次检查点验证差量多卷交付：跨卷共享、乱序、缺卷、峰值空间、索引计入上限。"""
    root = volumes.roots['primary'].parent
    work = root / 'delta-r001'
    work.mkdir(exist_ok=True)
    src = Store(Layout.at(root))

    ka = '机房/台账甲.bin'
    kb = '机房/台账乙.bin'
    kc = '机房/台账丙.bin'
    kd = '机房/台账丁.bin'
    a_old_parts = [b'alpha-block-' * 200, b'shared-block-' * 300, b'zeta-block-' * 150]
    y = a_old_parts[1]
    w = b'beta-tail-' * 200
    q = b'only-old-c-' * 200
    shared = b'cross-share-' * 400          # 新检查点内被乙、丁共用的运输块
    nb = b'new-beta-piece-' * 200
    d1 = b'delta-one-piece-' * 150
    d2 = b'delta-two-piece-' * 120

    # ---- 两次检查点：before 三个对象；旧介质只导出其中两个完整对象 ----
    a0 = publish(call, ka, a_old_parts)
    b0 = publish(call, kb, [y, w])
    c0 = publish(call, kc, [q])
    before = freeze(call, 'r001-旧检查点')
    olddir = work / 'old-media'
    with src.catalog.session() as db:
        exported = delta.export_old_media(db, src.volumes, before, str(olddir), keys=[ka, kb])
    assert {o['key'] for o in exported['objects']} == {ka, kb}

    # 甲：字节与 before 完全相同，只改分块边界（2000/2950/3000 重新切）。
    a_old = b''.join(a_old_parts)
    cuts = [0, 2000, 4950, len(a_old)]
    a_new_parts = [a_old[cuts[i]:cuts[i + 1]] for i in range(3)]
    a1 = publish(call, ka, a_new_parts)
    # 乙：沿用旧介质里同边界的 y 块，新增共用块 shared 与 nb。
    b1 = publish(call, kb, [y, shared, nb])
    # 丁：新对象，两个私有块夹着同一个 shared 块。
    d1_version = publish(call, kd, [d1, shared, d2])
    remove(call, kc, c0)
    after = freeze(call, 'r001-新检查点')

    # ---- 差量装箱：5600 字节硬上限（含随卷索引）----
    cap = 5600
    deliv = work / 'delivery'
    manifest = src.call(delta.create_delivery, before, after, str(olddir), str(deliv), cap,
                        physical=True)

    objs = {o['key']: o for o in manifest['objects']}
    assert objs[ka]['coverage'] == 'old-rechunk'
    assert all(b['origin'] == 'old' for b in objs[ka]['blocks'])
    kb_blocks = {b['digest']: b for b in objs[kb]['blocks']}
    assert kb_blocks[digest(y)]['origin'] == 'old'
    assert kb_blocks[digest(y)]['source']['kind'] == 'old-slice'
    assert manifest['stats']['ship_blocks'] == 4

    # 硬不变量：每个卷文件（索引+载荷+帧）都不越上限，且账面对得上。
    for record in manifest['volumes']:
        volume = delta.read_volume(deliv / record['file'])
        assert volume.size <= cap
        assert volume.size == delta.PREFIX_BYTES + record['header_bytes'] + record['payload_bytes']
        assert record['header_bytes'] > 100
    assert len(manifest['volumes']) == 3
    loc = manifest['block_location']
    # 确定性布局：卷1=丁的两个私有块；卷2=跨对象共享块；卷3=乙的 nb。
    assert loc[digest(d1)] == loc[digest(d2)] == 1
    assert loc[digest(shared)] == 2
    assert loc[digest(nb)] == 3
    assert sum(1 for v in manifest['volumes'] if digest(shared) in v['blocks']) == 1
    assert loc[digest(nb)] != loc[digest(shared)]
    assert loc[digest(d1)] != loc[digest(shared)] and loc[digest(d2)] != loc[digest(shared)]

    # 索引计入上限的边界：只够载荷、不够索引帧的 cap 必须被拒绝。
    too_small = work / 'cap-too-small'
    try:
        src.call(delta.create_delivery, before, after, str(olddir), str(too_small),
                 len(shared) + 200, physical=True)
        raise AssertionError('仅按载荷核算的上限不应装箱成功')
    except delta.DeltaError:
        pass
    roomy = work / 'cap-roomy'
    roomy_manifest = src.call(delta.create_delivery, before, after, str(olddir), str(roomy),
                              len(shared) + 1024, physical=True)
    assert all(v['bytes'] <= len(shared) + 1024 for v in roomy_manifest['volumes'])

    # ---- 乱序收到全部卷（文件名与到达顺序均打乱）----
    incoming = work / 'incoming'
    incoming.mkdir()
    for record in reversed(manifest['volumes']):
        shutil.copy2(deliv / record['file'], incoming / f'recv-{record["number"]}.lvol')
    report = delta.verify_delivery(str(deliv), str(olddir), str(incoming))
    assert report['ready'] is True
    assert report['volumes_received'] == [1, 2, 3]
    assert report['counts']['objects_verified'] == 3
    shuffled_paths = [incoming / f'recv-{n}.lvol' for n in (3, 1, 2)]
    assert set(delta.scan_paths(shuffled_paths)) == {1, 2, 3}

    # ---- 缺卷：缺卷 3（nb 所在），只有乙不可交付，恢复端不得物化 ----
    miss_nb = work / 'missing-nb'
    miss_nb.mkdir()
    for record in manifest['volumes']:
        if record['number'] != 3:
            shutil.copy2(deliv / record['file'], miss_nb / f'recv-{record["number"]}.lvol')
    r_missing = delta.verify_delivery(str(deliv), str(olddir), str(miss_nb))
    assert r_missing['ready'] is False
    assert r_missing['missing_volumes'] == [3]
    gaps = {u['digest']: u for u in r_missing['unresolved']}
    assert gaps[digest(nb)]['needed_by'] == [kb]
    assert next(o for o in r_missing['objects'] if o['key'] == kd)['status'] == 'verified'
    bad_out = work / 'recovered-missing'
    try:
        delta.recover_delivery(str(deliv), str(olddir), str(bad_out), str(miss_nb))
        raise AssertionError('缺卷时恢复必须拒绝交付')
    except delta.DeliveryIncomplete:
        pass
    assert not bad_out.exists()

    # ---- 缺共享卷 2：乙、丁同时失去 shared 的引用 ----
    miss_share = work / 'missing-share'
    miss_share.mkdir()
    for record in manifest['volumes']:
        if record['number'] != 2:
            shutil.copy2(deliv / record['file'], miss_share / f'recv-{record["number"]}.lvol')
    r_share = delta.verify_delivery(str(deliv), str(olddir), str(miss_share))
    assert r_share['missing_volumes'] == [2]
    shared_gap = next(u for u in r_share['unresolved'] if u['digest'] == digest(shared))
    assert set(shared_gap['needed_by']) == {kb, kd}
    bad_share_out = work / 'recovered-missing-share'
    try:
        delta.recover_delivery(str(deliv), str(olddir), str(bad_share_out), str(miss_share))
        raise AssertionError('缺共享卷时恢复必须拒绝交付')
    except delta.DeliveryIncomplete:
        pass
    assert not bad_share_out.exists()

    # ---- 峰值空间：口径核算 + 预算硬拦截 ----
    peak = report['peak_space']
    assert peak['staging_volumes_bytes'] == sum(v['bytes'] for v in manifest['volumes'])
    assert peak['vault_blocks_bytes'] == sum(b['size'] for b in manifest['required'])
    assert peak['projected_peak_new_bytes'] > peak['vault_blocks_bytes']
    over_budget = work / 'recovered-budget'
    try:
        delta.recover_delivery(str(deliv), str(olddir), str(over_budget), str(incoming),
                               space_budget=1)
        raise AssertionError('峰值空间超预算必须拒绝')
    except delta.SpaceBudgetExceeded:
        pass
    assert not over_budget.exists()

    # ---- 核完所有必需引用后交付：物化新砾仓并读回字节 ----
    recovered = work / 'recovered'
    receipt = delta.recover_delivery(
        str(deliv), str(olddir), str(recovered), str(incoming),
        space_budget=peak['projected_peak_new_bytes'])
    assert receipt['checkpoint']['id'] == after
    assert (recovered / 'recovery-receipt.json').is_file()
    rec = Store(Layout.at(recovered))
    with rec.catalog.session() as db:
        point = db.execute('SELECT name,status FROM checkpoints WHERE id=?', (after,)).fetchone()
        assert point['name'] == 'r001-新检查点' and point['status'] == 'active'
        assert {r['key'] for r in checkpoints.items(db, after)} == {ka, kb, kd}
        cases = ((ka, a1, a_old),
                 (kb, b1, b''.join([y, shared, nb])),
                 (kd, d1_version, b''.join([d1, shared, d2])))
        for key, version, expected in cases:
            entry, data = reads.read_version(db, rec.volumes, key, version)
            assert entry['id'] == version and data == expected
            assert digest(data) == digest(expected)
    assert rec.volumes.probe('primary', digest(shared)).state == 'valid'
    assert receipt['peak_space']['observed']['vault_bytes'] >= peak['vault_blocks_bytes']
    assert receipt['peak_space']['observed']['volume_bytes'] == peak['staging_volumes_bytes']

    # ---- HTTP 入口冒烟（源服务就在本仓上）----
    http_pack = post(call, '/delta/pack', {'before': before, 'after': after,
                                            'old_media': str(olddir),
                                            'out': str(work / 'http-delivery'), 'cap': cap}, 201)
    assert http_pack['delivery_id'] == manifest['delivery_id']
    http_report = post(call, '/delta/verify',
                       {'delivery': str(work / 'http-delivery'), 'old_media': str(olddir)}, 200)
    assert http_report['ready'] is True
    http_receipt = post(call, '/delta/recover',
                         {'delivery': str(work / 'http-delivery'), 'old_media': str(olddir),
                          'out': str(work / 'http-recovered')}, 201)
    assert http_receipt['checkpoint']['id'] == after
    blocked = post(call, '/delta/recover',
                   {'delivery': str(deliv), 'old_media': str(olddir),
                    'incoming': str(miss_nb), 'out': str(work / 'http-bad')}, 409)
    assert blocked['report']['ready'] is False
    assert blocked['report']['missing_volumes'] == [3]

    print(f'  差量交付 {len(manifest["volumes"])} 卷 / '
          f'运输块 {manifest["stats"]["ship_blocks"]} 个 / '
          f'旧介质派生块 {manifest["stats"]["old_blocks"]} 个；'
          f'共享块 {digest(shared)[:12]} 在卷 2 被乙、丁跨卷引用；'
          f'缺卷与峰值预算拦截、乱序恢复均通过')


def exercise(call, volumes, flow):
    if flow == 'delta':
        exercise_delta(call, volumes)
        return
    a, b, c, before, later, b2, after = seed(call)
    point = f'/checkpoints/{before}'
    shared = digest(SHARED)
    if flow == 'stage':
        session = open_upload(call, A, 2)
        assert stage(call, session, 1, TAIL)['duplicate'] is False
        assert stage(call, session, 1, TAIL)['duplicate'] is True
        stage(call, session, 1, OLD, 409)
        assert call(f'/uploads/{session}')['parts'][0]['digest'] == digest(TAIL)
    elif flow == 'publish':
        session = open_upload(call, A, 1)
        post(call, f'/uploads/{session}/publish', expected=409)
        stage(call, session, 0, OLD)
        other = publish(call, A, [TAIL])
        post(call, f'/uploads/{session}/publish', expected=409)
        assert read(call, A) == TAIL and other > later
        repeat = open_upload(call, A, 0)
        assert post(call, f'/uploads/{repeat}/publish') == post(call, f'/uploads/{repeat}/publish')
    elif flow == 'read':
        volumes.path('primary', shared).write_bytes(b'damaged')
        assert read(call, A, version=a, start=len(SHARED)-2, end=len(SHARED)+3) == SHARED[-2:] + OLD[:3]
        read(call, A, 416, version=a, end=99999)
        volumes.path('mirror', shared).unlink()
        assert read(call, A, version=a, start=10, end=10) == b''
        read(call, A, 503, version=a)
    elif flow == 'remove':
        remove(call, A, a, 409)
        remove(call, A, later)
        read(call, A, 404)
        assert read(call, A, version=later) == SHARED + NEW
    elif flow == 'checkpoint':
        assert len(call(point)['objects']) == 3
        assert len(call(f'/checkpoints/{after}')['objects']) == 2
        post(call, '/checkpoints', {'name': '冬季归档'}, 409)
    elif flow in ('hold', 'retire'):
        for name in ('法律核验', '介质验证'):
            post(call, point + '/holds', {'name': name, 'enabled': True})
        post(call, point + '/holds', {'name': '法律核验', 'enabled': True}, 409)
        post(call, point + '/holds', {'name': '法律核验', 'enabled': False})
        post(call, point + '/retire', expected=409)
        assert call(point)['locks'] == ['介质验证']
        if flow == 'retire':
            post(call, point + '/holds', {'name': '介质验证', 'enabled': False})
            assert post(call, point + '/retire')['status'] == 'retired'
            assert a in post(call, '/reclaim', expected=201)['versions']
    elif flow == 'compare':
        route = f'/checkpoints/compare?before={before}&after={after}'
        assert {r['key']: r['kind'] for r in call(route)} == {A: 'changed', B: 'republished', C: 'removed'}
        post(call, point + '/retire')
        call(route, expected=409)
    elif flow == 'abort':
        x, y = (open_upload(call, key, 1) for key in (A, B))
        for session in (x, y):
            stage(call, session, 0, LOOSE)
        post(call, f'/uploads/{x}/abort')
        stage(call, x, 0, LOOSE, 409)
        assert digest(LOOSE) not in {x['digest'] for x in post(call, '/reclaim', expected=201)['blocks']}
        post(call, f'/uploads/{y}/abort')
        assert digest(LOOSE) in {x['digest'] for x in post(call, '/reclaim', expected=201)['blocks']}
    elif flow == 'mirror':
        novel = digest(NEW)
        volumes.path('primary', novel).write_bytes(b'bad')
        result = post(call, f'/checkpoints/{after}/mirror')
        assert {x['digest']: x['state'] for x in result}[novel] == 'unavailable'
        volumes.path('primary', novel).write_bytes(NEW)
        result = post(call, f'/checkpoints/{after}/mirror')
        assert {x['digest']: x['state'] for x in result}[novel] == 'copied' and len(result) == 3
    elif flow == 'scrub':
        volumes.path('primary', shared).write_bytes(b'bad')
        volumes.path('mirror', digest(OLD)).unlink()
        result = call(point + '/scrub')
        assert {r['digest']: r['primary'] for r in result['blocks']}[shared] == 'corrupt'
        assert all(o['readable'] for o in result['objects'])
        volumes.path('mirror', shared).unlink()
        assert {o['key']: o['readable'] for o in call(point + '/scrub')['objects']} == {A: False, B: False, C: True}
    elif flow == 'heal':
        request = {'digest': shared, 'target': 'primary'}
        volumes.path('primary', shared).write_bytes(b'bad')
        assert post(call, '/heal', request)['state'] == 'healed'
        assert volumes.path('primary', shared).read_bytes() == SHARED
        volumes.path('primary', shared).unlink()
        volumes.path('mirror', shared).unlink()
        post(call, '/heal', request, 503)
        assert not volumes.path('primary', shared).exists()
    elif flow in ('plan', 'sweep'):
        post(call, point + '/retire')
        old = post(call, '/reclaim', expected=201)
        assert [x['digest'] for x in old['blocks']] == [digest(OLD)]
        assert {a, b, c}.issubset(old['versions']) and shared not in [x['digest'] for x in old['blocks']]
        if flow == 'sweep':
            session = open_upload(call, C, 1)
            stage(call, session, 0, OLD)
            post(call, f"/reclaim/{old['id']}/apply", expected=409)
            assert read(call, A, version=a) == SHARED + OLD + SHARED
            fresh = post(call, '/reclaim', expected=201)
            assert post(call, f"/reclaim/{fresh['id']}/apply")['deleted_versions'] == 3
            assert read(call, A) == SHARED + NEW and volumes.path('primary', digest(OLD)).exists()
    elif flow == 'usage':
        first = call('/usage')
        assert first['head_bytes'] == len(SHARED)*2+len(NEW)+len(TAIL)
        assert first['retained_block_bytes'] == sum(map(len, [SHARED, OLD, NEW, TAIL]))
        volumes.path('mirror', shared).unlink()
        second = call('/usage')
        assert second['physical_bytes']['mirror'] == first['physical_bytes']['mirror'] - len(SHARED)
        assert second['retained_block_bytes'] == first['retained_block_bytes']
    elif flow == 'bundle':
        volumes.path('primary', shared).unlink()
        with ZipFile(BytesIO(call(point + '/bundle'))) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            assert manifest['format'] == 1 and len(manifest['objects']) == 3
            for obj in manifest['objects']:
                data = archive.read(obj['path'])
                assert digest(data) == obj['sha256'] and data == read(call, obj['key'], version=obj['version'])
        volumes.path('mirror', shared).unlink()
        call(point + '/bundle', expected=503)


FLOWS = ('stage','publish','read','remove','checkpoint','retire','compare','hold','abort','mirror','scrub','heal','plan','sweep','usage','bundle','delta')


def main():
    options = argparse.ArgumentParser()
    options.add_argument('flow', choices=(*FLOWS, 'all', 'seed'))
    options.add_argument('--url', default='http://127.0.0.1:8746')
    args = options.parse_args()
    if args.flow == 'seed':
        call = client(args.url.rstrip('/'))
        if call('/objects') or call('/checkpoints'):
            options.error('样例只能导入空仓')
        print('已导入样例', seed(call))
        return
    for flow in FLOWS if args.flow == 'all' else (args.flow,):
        with local_vault() as (call, volumes):
            exercise(call, volumes, flow)
            print(f'{flow}：通过')


if __name__ == '__main__':
    main()
