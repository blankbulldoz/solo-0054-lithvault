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


def undo(call, token, expected=200):
    return post(call, '/objects/undo', {'token': token}, expected)


def grants(call, key):
    return call('/objects/undo-grants?' + urlencode({'key': key}))


class FakeClock:
    def __init__(self):
        self.moment = 1_000_000.0

    def __call__(self):
        return self.moment

    def advance(self, seconds):
        self.moment += seconds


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
        clock = FakeClock()
        store = Store(Layout.at(root), clock=clock)
        with LocalServer(('127.0.0.1', 0), store) as server:
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
            thread.start()
            try:
                yield client(f'http://127.0.0.1:{server.server_port}'), store.volumes, clock
            finally:
                server.shutdown()
                thread.join()


def exercise(call, volumes, clock, flow):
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
            clock.advance(901)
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
        clock.advance(901)  # let the undo window of the seeded delete marker lapse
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
    elif flow == 'undo':
        # 连续删除标记：旧凭据被新标记取代；撤销恢复准确的删除前版本，即使中间插入过发布。
        first = publish(call, A, [SHARED, OLD, SHARED])
        marker_one = remove(call, A, first)
        assert read(call, A, 404)
        middle = publish(call, A, [SHARED, NEW])  # 另一次发布插入删除与撤销之间
        second_marker = remove(call, A, middle)
        # 旧撤销凭据不能盖过新头
        undo(call, marker_one['undo']['token'], 409)
        active_grants = grants(call, A)
        assert len(active_grants) == 1 and active_grants[0]['token'] == second_marker['undo']['token']
        restored = undo(call, second_marker['undo']['token'])
        assert restored['version'] == middle and read(call, A) == SHARED + NEW
        # 凭据一次性：重复使用被拒
        undo(call, second_marker['undo']['token'], 409)
        # 新对象与旧对象隐含共享内容：再删一次并撤销，共享块始终保留
        marker = remove(call, A, middle)
        preview = post(call, '/reclaim', expected=201)
        assert {digest(SHARED), digest(NEW)} not in {row['digest'] for row in preview['blocks']}
        assert middle not in preview['versions']
        undo(call, marker['undo']['token'])
        assert read(call, A) == SHARED + NEW
        # 撤销窗口到期：凭据失效，旧版本重新获得回收资格
        clock.advance(901)
        assert grants(call, A) == []
        undo(call, marker['undo']['token'], 409)
        aged = post(call, '/reclaim', expected=201)
        assert first in aged['versions']
    elif flow == 'undo-window':
        # 临近到期执行预览和撤销：窗口内物理根受保护，到期后恢复原回收资格。
        private = b'marble' * 220
        window_key = '临桶/窗口.bin'
        version_one = publish(call, window_key, [private])
        marker = remove(call, window_key, version_one)
        token_value = marker['undo']['token']
        # 窗口内：版本与块都不是回收候选，物理根保留
        inside = post(call, '/reclaim', expected=201)
        assert version_one not in inside['versions']
        assert digest(private) not in {row['digest'] for row in inside['blocks']}
        assert volumes.path('primary', digest(private)).exists()
        # 逼近到期边界前一刻撤销仍然成功，恢复删除前准确版本
        clock.advance(899)
        restored = undo(call, token_value)
        assert restored['version'] == version_one and read(call, window_key) == private
        # 另一轮：到期瞬间撤销被拒，预览可回收该版本与独有块，执行回收后物理块消失
        again = remove(call, window_key, version_one)
        clock.advance(900)
        undo(call, again['undo']['token'], 409)
        preview = post(call, '/reclaim', expected=201)
        assert version_one in preview['versions']
        tail_digest = digest(private)
        assert tail_digest in {row['digest'] for row in preview['blocks']}
        applied = post(call, f"/reclaim/{preview['id']}/apply")
        assert applied['deleted_blocks'] >= 1 and not volumes.path('primary', tail_digest).exists()
        # 旧版本清单已由回收移除后，凭据无法恢复不存在的版本
        undo(call, again['undo']['token'], 409)


FLOWS = ('stage','publish','read','remove','checkpoint','retire','compare','hold','abort','mirror','scrub','heal','plan','sweep','usage','bundle','undo','undo-window')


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
        with local_vault() as (call, volumes, clock):
            exercise(call, volumes, clock, flow)
            print(f'{flow}：通过')


if __name__ == '__main__':
    main()
