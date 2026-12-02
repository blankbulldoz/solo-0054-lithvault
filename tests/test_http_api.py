"""镜像计划 HTTP 入口的端到端测试：真实元数据目录 + 双盘 + HTTP 服务。"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lithvault.config import Layout
from lithvault.server import Server
from lithvault.store import Store
from lithvault.identity import digest


def _call(base, path, body=None, expected=200):
    headers = {}
    data = None
    if body is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(body).encode()
    request = Request(base + '/api' + path, data=data, method='POST', headers=headers)
    try:
        response = urlopen(request, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read()
        assert response.code == expected, (path, response.code, raw[:200])
        return json.loads(raw)


class MirrorPlanHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        self.store = Store(Layout.at(root))
        self.server = Server(('127.0.0.1', 0), self.store)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={'poll_interval': 0.05})
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        # 直接写元数据和主盘块，绕过上传流程以聚焦镜像计划链路。
        blocks = [(digest(f'block-{i}'.encode()), f'block-{i}'.encode())
                  for i in range(4)]
        with self.store.catalog.session(write=True) as db:
            for key, payload in blocks:
                db.execute('INSERT OR IGNORE INTO blocks(digest,size) VALUES(?,?)',
                           (key, len(payload)))
            v1 = self._version(db, 1, blocks[:2])
            v2 = self._version(db, 2, blocks[1:3])
            v3 = self._version(db, 3, blocks[3:4])
        for key, payload in blocks:
            path = self.store.volumes.path('primary', key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        self.versions = (v1, v2, v3)

    @staticmethod
    def _version(db, index, blocks):
        version = db.execute('INSERT INTO versions(key,bytes,signature,deleted) '
                             "VALUES(?,?, '',0)", (f'k{index}',
                                                   sum(len(p) for _, p in blocks))).lastrowid
        for ordinal, (key, _payload) in enumerate(blocks):
            db.execute('INSERT INTO version_blocks VALUES(?,?,?)', (version, ordinal, key))
        db.execute('INSERT INTO heads VALUES(?,?)', (f'k{index}', version))
        return version

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self._tmp.cleanup()

    def test_preview_apply_recovery_over_http(self):
        v1, v2, v3 = self.versions
        plan = _call(self.base, '/mirror-plans',
                     {'budget': 100,
                      'objects': [{'version': v1, 'weight': 90},
                                  {'version': v2, 'weight': 80},
                                  {'version': v3, 'weight': 5}]}, expected=201)
        self.assertIn('plan_id', plan)
        self.assertTrue(plan['proven_optimal'])
        self.assertGreater(plan['recovered_weight'], 0)
        self.assertEqual(plan['object_keys'][str(v1)], 'k1')

        result = _call(self.base, f"/mirror-plans/{plan['plan_id']}/apply",
                       {'strict': False})
        self.assertIn(result['state'], ('applied', 'noop'))
        self.assertEqual(result['recovered_weight'], plan['recovered_weight'])

        # 未知计划返回 404；坏参数返回 400。
        _call(self.base, '/mirror-plans/deadbeefdeadbeefdeadbeefdeadbeef/apply',
              {'strict': True}, expected=404)
        _call(self.base, '/mirror-plans', {'budget': -1, 'objects': []}, expected=400)

    def test_strict_apply_rejects_drift(self):
        v1, _v2, _v3 = self.versions
        plan = _call(self.base, '/mirror-plans',
                     {'budget': 100, 'objects': [{'version': v1, 'weight': 90}]},
                     expected=201)
        # 破坏主盘上 v1 的第一个块，制造预览后漂移。
        first = plan['write_blocks'][0] if plan['write_blocks'] else None
        self.assertIsNotNone(first)
        target = self.store.volumes.path('primary', first)
        target.write_bytes(b'x' * target.stat().st_size)
        _call(self.base, f"/mirror-plans/{plan['plan_id']}/apply",
              {'strict': True}, expected=409)


if __name__ == '__main__':
    unittest.main()
