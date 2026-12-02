"""Exercise the HTTP entry points against real temporary block files."""
import argparse
from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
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

# 成组发布案例：空间索引与对应数据同批发布，清单作为第三个成员制造未完成会话。
INDEX_KEY = '测绘/空间索引.geojson'
BATCH_KEY = '测绘/片区数据.bin'
META_KEY = '测绘/批次清单.json'
PAIR_INDEX_KEY = '测绘/北岭空间索引.geo'
PAIR_DATA_KEY = '测绘/北岭数据.bin'
CANCEL_KEY = '测绘/取消组样例.bin'
LOST_KEY = '测绘/掉块组样例.bin'

INDEX_OLD = b'{"layer":"spatial-index","generation":1}\n' * 60
BATCH_OLD = b'BATCH-DATA-GENERATION-1-' * 300
META_OLD = b'META-MANIFEST-GENERATION-1\n' * 120
CANCEL_PAYLOAD = b'cancel-group-session-block' * 50
LOST_PAYLOAD = b'lost-block-content-for-group' * 80

GROUP_SHARED = b'group-shared-block::' * 120
INDEX_HEAD = b'# spatial index header\n' * 40
INDEX_TAIL = b'# spatial index tail entries\n' * 60
BATCH_TAIL = b'batch-data-tail-block-' * 90
META_ONE = b'meta-manifest-part-one-' * 80
META_TWO = b'meta-manifest-part-two-' * 80
COMPETE_INDEX = b'COMPETING-INDEX-HEAD-INDEPENDENT-GENERATION\n' * 100

INDEX_NEW = INDEX_HEAD + GROUP_SHARED + INDEX_TAIL
BATCH_NEW = GROUP_SHARED + BATCH_TAIL
META_NEW = META_ONE + META_TWO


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


def group_create(call, sessions, name=None, expected=201, **extra):
    body = {'sessions': sessions}
    if name is not None:
        body['name'] = name
    body.update(extra)
    return post(call, '/groups', body, expected)


def group_publish(call, group, expected=200):
    return post(call, f'/groups/{group}/publish', None, expected)


def group_get(call, group, expected=200):
    return call(f'/groups/{group}', expected=expected)


def heads_map(call):
    return {row['key']: row for row in call('/objects')}


def history_ids(call, key):
    return [row['id'] for row in call('/objects/history?' + urlencode({'key': key}))]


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


def exercise(call, volumes, flow):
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
    elif flow == 'group':
        # 基线：空间索引、对应数据、批次清单三个键各有原对象头（单对象发布建立）。
        idx_v1 = publish(call, INDEX_KEY, [INDEX_OLD])
        batch_v1 = publish(call, BATCH_KEY, [BATCH_OLD])
        meta_v1 = publish(call, META_KEY, [META_OLD])
        assert read(call, INDEX_KEY) == INDEX_OLD
        assert read(call, BATCH_KEY) == BATCH_OLD
        assert read(call, META_KEY) == META_OLD

        # 组 G 的三个会话：索引与数据引用同一个共享块；清单会话先只收到一块。
        s_idx = open_upload(call, INDEX_KEY, 3)
        s_batch = open_upload(call, BATCH_KEY, 2)
        s_meta = open_upload(call, META_KEY, 2)
        stage(call, s_idx, 0, INDEX_HEAD)
        stage(call, s_idx, 1, GROUP_SHARED)
        stage(call, s_idx, 2, INDEX_TAIL)
        shared_resp = stage(call, s_batch, 0, GROUP_SHARED)
        assert shared_resp['digest'] == digest(GROUP_SHARED)
        stage(call, s_batch, 1, BATCH_TAIL)
        stage(call, s_meta, 0, META_ONE)
        shared_digest = digest(GROUP_SHARED)
        assert volumes.path('primary', shared_digest).is_file()

        # 建组只绑定会话与基线，不移动任何对象头。
        g = group_create(call, [s_idx, s_batch, s_meta], name='索引与数据同批')
        gid = g['id']
        assert g['status'] == 'open' and g['receipt'] is None
        assert [m['session'] for m in g['members']] == [s_idx, s_batch, s_meta]
        assert {(m['key'], m['base']) for m in g['members']} == {
            (INDEX_KEY, idx_v1), (BATCH_KEY, batch_v1), (META_KEY, meta_v1)}

        # 有未完成会话：整组拒绝；不写版本、不动头，会话与已接收块保留。
        rejected = group_publish(call, gid, 409)
        assert rejected['code'] == 'group_not_ready'
        assert any(p['code'] == 'parts_incomplete' and p['session'] == s_meta
                   and p['received'] == 1 and p['expected'] == 2
                   for p in rejected['details']['problems'])
        heads = heads_map(call)
        assert heads[INDEX_KEY]['id'] == idx_v1
        assert heads[BATCH_KEY]['id'] == batch_v1
        assert heads[META_KEY]['id'] == meta_v1
        assert read(call, INDEX_KEY) == INDEX_OLD
        assert read(call, BATCH_KEY) == BATCH_OLD
        assert read(call, META_KEY) == META_OLD
        assert call(f'/uploads/{s_meta}')['status'] == 'open'

        # 收齐最后一块后，索引键被组外的独立单对象发布换代（竞争对象头）。
        stage(call, s_meta, 1, META_TWO)
        s_compete = open_upload(call, INDEX_KEY, 1)
        stage(call, s_compete, 0, COMPETE_INDEX)
        compete_v = post(call, f'/uploads/{s_compete}/publish')['version']
        assert compete_v > idx_v1 and read(call, INDEX_KEY) == COMPETE_INDEX

        # 组发布撞上竞争头：结构化冲突指认占用者；整组在事务中回滚。
        conflict = group_publish(call, gid, 409)
        assert conflict['code'] == 'group_keys_occupied'
        changed = [p for p in conflict['details']['problems'] if p['code'] == 'head_changed']
        assert len(changed) == 1
        race = changed[0]
        assert race['key'] == INDEX_KEY and race['base'] == idx_v1 and race['current'] == compete_v
        assert race['occupant'] == {'kind': 'upload', 'id': s_compete, 'version': compete_v}

        # 失败后保留状态：组仍开放，三个会话仍开放且序号块齐全，原头仍可用。
        view = group_get(call, gid)
        assert view['status'] == 'open' and view['receipt'] is None
        live = {m['session']: m for m in view['members']}
        assert all(live[s]['session_status'] == 'open' for s in (s_idx, s_batch, s_meta))
        assert live[s_meta]['received'] == 2
        assert [p['ordinal'] for p in call(f'/uploads/{s_idx}')['parts']] == [0, 1, 2]
        assert [p['ordinal'] for p in call(f'/uploads/{s_batch}')['parts']] == [0, 1]
        assert [p['ordinal'] for p in call(f'/uploads/{s_meta}')['parts']] == [0, 1]
        assert read(call, INDEX_KEY, version=idx_v1) == INDEX_OLD
        assert read(call, BATCH_KEY) == BATCH_OLD
        assert read(call, META_KEY) == META_OLD
        heads = heads_map(call)
        assert heads[INDEX_KEY]['id'] == compete_v
        assert heads[BATCH_KEY]['id'] == batch_v1 and heads[META_KEY]['id'] == meta_v1

        # 原样重试从未完成的组：仍是同一冲突，不能被当成已完成组回放。
        retry = group_publish(call, gid, 409)
        assert retry['code'] == 'group_keys_occupied' and retry['details']['group'] == gid

        # 后来另组 G2 用基于新头的新会话占据同批三个键并同批发布成功。
        t_idx = open_upload(call, INDEX_KEY, 3)
        t_batch = open_upload(call, BATCH_KEY, 2)
        t_meta = open_upload(call, META_KEY, 2)
        for i, piece in enumerate((INDEX_HEAD, GROUP_SHARED, INDEX_TAIL)):
            stage(call, t_idx, i, piece)
        for i, piece in enumerate((GROUP_SHARED, BATCH_TAIL)):
            stage(call, t_batch, i, piece)
        for i, piece in enumerate((META_ONE, META_TWO)):
            stage(call, t_meta, i, piece)
        gid2 = group_create(call, [t_idx, t_batch, t_meta], name='索引数据同批-重建组')['id']
        committed = group_publish(call, gid2)
        assert committed['replayed'] is False and committed['status'] == 'published'
        g2_versions = committed['versions']
        idx_g2 = g2_versions[INDEX_KEY]
        batch_g2 = g2_versions[BATCH_KEY]
        meta_g2 = g2_versions[META_KEY]
        assert idx_g2 > compete_v and batch_g2 > batch_v1 and meta_g2 > meta_v1

        # 整组同时对读者可见；成组读者按当前头或组回执固定版本都能拼回内容。
        assert read(call, INDEX_KEY) == INDEX_NEW
        assert read(call, BATCH_KEY) == BATCH_NEW
        assert read(call, META_KEY) == META_NEW
        receipt2 = group_get(call, gid2)['receipt']
        pinned_sessions = {INDEX_KEY: t_idx, BATCH_KEY: t_batch, META_KEY: t_meta}
        for key, expected in ((INDEX_KEY, INDEX_NEW), (BATCH_KEY, BATCH_NEW), (META_KEY, META_NEW)):
            assert read(call, key, version=receipt2['versions'][key]) == expected

        # 再重试旧组 G：三个键均已被后来的 G2 占用，冲突必须逐键指认 G2。
        stale = group_publish(call, gid, 409)
        assert stale['code'] == 'group_keys_occupied'
        occupants = {p['key']: p.get('occupant')
                     for p in stale['details']['problems'] if p['code'] == 'head_changed'}
        assert set(occupants) == {INDEX_KEY, BATCH_KEY, META_KEY}
        for key, occupant in occupants.items():
            assert occupant == {'kind': 'group', 'id': gid2,
                                'session': pinned_sessions[key],
                                'version': receipt2['versions'][key]}

        # 已完成组 G3 的重试：即使其键后来被单对象发布换代，也原样回放首次回执。
        p_idx = open_upload(call, PAIR_INDEX_KEY, 2)
        p_data = open_upload(call, PAIR_DATA_KEY, 1)
        stage(call, p_idx, 0, INDEX_HEAD)
        stage(call, p_idx, 1, GROUP_SHARED)  # 跨批次再次引用同一共享块
        stage(call, p_data, 0, GROUP_SHARED)
        g3id = group_create(call, [p_idx, p_data], name='第二批次索引数据')['id']
        first3 = group_publish(call, g3id)
        assert first3['replayed'] is False
        v3i = first3['versions'][PAIR_INDEX_KEY]
        v3d = first3['versions'][PAIR_DATA_KEY]
        later3 = publish(call, PAIR_INDEX_KEY, [COMPETE_INDEX])
        assert later3 > v3i
        replay3 = group_publish(call, g3id)
        assert replay3['replayed'] is True
        assert replay3['versions'] == {PAIR_INDEX_KEY: v3i, PAIR_DATA_KEY: v3d}
        assert replay3['members'] == first3['members']
        assert history_ids(call, PAIR_INDEX_KEY)[0] == later3
        assert v3i in history_ids(call, PAIR_INDEX_KEY)
        # 成组读者凭 G3 回执固定版本读取，不受后来单对象换代影响。
        assert read(call, PAIR_INDEX_KEY, version=v3i) == INDEX_HEAD + GROUP_SHARED
        assert read(call, PAIR_DATA_KEY, version=v3d) == GROUP_SHARED
        assert read(call, PAIR_INDEX_KEY) == COMPETE_INDEX
        assert group_get(call, g3id)['status'] == 'published'

        # 取消未发布组只解除组绑定：会话与已接收块保留，单对象发布链路照常可用。
        c_s = open_upload(call, CANCEL_KEY, 1)
        stage(call, c_s, 0, CANCEL_PAYLOAD)
        cgid = group_create(call, [c_s], name='待取消组')['id']
        assert post(call, f'/groups/{cgid}/cancel') == {
            'id': cgid, 'status': 'aborted', 'released_sessions': [c_s]}
        group_publish(call, cgid, 409)
        c_view = call(f'/uploads/{c_s}')
        assert c_view['status'] == 'open'
        assert c_view['parts'][0]['digest'] == digest(CANCEL_PAYLOAD)
        assert post(call, f'/uploads/{c_s}/publish')['version'] > 0
        assert read(call, CANCEL_KEY) == CANCEL_PAYLOAD

        # 物理块缺失时整组拒绝且不动头；同位置重传可信字节后重试成功。
        l_s = open_upload(call, LOST_KEY, 1)
        stage(call, l_s, 0, LOST_PAYLOAD)
        lgid = group_create(call, [l_s])['id']
        volumes.path('primary', digest(LOST_PAYLOAD)).unlink()
        lost = group_publish(call, lgid, 409)
        assert lost['code'] == 'group_not_ready'
        assert any(p['code'] == 'block_unavailable' and p['digest'] == digest(LOST_PAYLOAD)
                   for p in lost['details']['problems'])
        assert LOST_KEY not in heads_map(call)
        stage(call, l_s, 0, LOST_PAYLOAD)
        recovered = group_publish(call, lgid)
        assert recovered['status'] == 'published' and recovered['replayed'] is False
        assert read(call, LOST_KEY) == LOST_PAYLOAD

        # 竞争头也可能来自组内会话自身的单对象发布：占用者必须回溯到该会话，
        # 而不是被误记为尚未提交的组；未受竞争的另一成员取消组后仍可单对象发布。
        sm_index_key = '测绘/成员自发布索引.bin'
        sm_data_key = '测绘/成员自发布数据.bin'
        sm_idx = open_upload(call, sm_index_key, 1)
        sm_data = open_upload(call, sm_data_key, 1)
        stage(call, sm_idx, 0, COMPETE_INDEX)
        stage(call, sm_data, 0, BATCH_TAIL)
        sm_gid = group_create(call, [sm_idx, sm_data])['id']
        sm_ver = post(call, f'/uploads/{sm_idx}/publish')['version']
        sm_conflict = group_publish(call, sm_gid, 409)
        assert sm_conflict['code'] == 'group_keys_occupied'
        sm_hc = [p for p in sm_conflict['details']['problems']
                 if p['code'] == 'head_changed' and p['key'] == sm_index_key][0]
        assert sm_hc['occupant'] == {'kind': 'upload', 'id': sm_idx, 'version': sm_ver}
        assert call(f'/uploads/{sm_data}')['status'] == 'open'
        post(call, f'/groups/{sm_gid}/cancel')
        assert post(call, f'/uploads/{sm_data}/publish')['version'] > 0
        assert read(call, sm_data_key) == BATCH_TAIL

        # 入口校验与未知资源：空组、重复会话、未知会话/组分别给出 400/404。
        post(call, '/groups', {'sessions': []}, expected=400)
        post(call, '/groups', {'sessions': [s_idx, s_idx]}, expected=400)
        post(call, '/groups', {'sessions': ['a' * 32]}, expected=404)
        group_publish(call, 'b' * 32, expected=404)
        group_get(call, 'c' * 32, expected=404)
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


FLOWS = ('stage','publish','read','remove','checkpoint','retire','compare','hold','abort','mirror','scrub','heal','plan','sweep','usage','bundle','group')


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
