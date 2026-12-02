"""旧归档 SHA-512 兼容通道的单元与 HTTP 端到端测试（仅标准库）。

覆盖题目要求的三条发布路径与关键不变量：
- 重复引用：同一旧 SHA-512 在不同序号重复，按 SHA-256 去重且顺序保留；
- 单个块损坏：SHA-512 核验拒绝、重传清单精确、正确重传后发布；
- 同键更新：版本代际、凭据前后关联、发布重试幂等、旧清单顺序可追溯；
- 双身份绑定、凭据复验（含篡改）、签收幂等、中止与校验规则；
- 真实 HTTP 路由 /api/legacy/* 的端到端链路。
"""
import copy
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lithvault import legacy, reachability, reads, reclaim
from lithvault.config import Layout
from lithvault.errors import Conflict, VaultError
from lithvault.identity import digest, fingerprint
from lithvault.server import Handler, Server
from lithvault.store import Store

A = b'unit-dup-alpha-' * 120
B = b'unit-dup-bravo-' * 100
C = b'unit-dup-charlie-' * 90
D = b'unit-corrupt-delta-' * 110
E = b'unit-corrupt-echo-' * 130
F = b'unit-corrupt-foxtrot-' * 80
U1 = b'unit-update-one-' * 100
U2 = b'unit-update-two-' * 120
U3 = b'unit-update-three-' * 110

KEY = '测试/旧通道对象.bin'


def s512(data):
    return hashlib.sha512(data).hexdigest()


def block(data):
    return {'digest': s512(data), 'size': len(data)}


class LegacyChannelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='lithvault-legacy-test-')
        self.root = Path(self._tmp.name)
        self.store = Store(Layout.at(self.root))

    def tearDown(self):
        self._tmp.cleanup()

    def sign(self, key=KEY, blocks=None, **extra):
        body = {'key': key, 'blocks': blocks if blocks is not None else [block(A)]}
        body.update(extra)
        return self.store.call(legacy.sign_manifest, body, physical=True)

    def publish(self, manifest_id):
        return self.store.call(legacy.publish_manifest, manifest_id, physical=True)

    def test_duplicate_references_keep_order_and_dedup_by_sha256(self):
        view = self.sign(blocks=[block(A), block(B), block(A), block(C)])
        mid = view['manifest_id']
        repeated = view['report']['repeated_references']
        self.assertEqual([r['ordinals'] for r in repeated], [[0, 2]])
        self.assertEqual(repeated[0]['old_digest'], s512(A))

        self.store.call(legacy.receive_ordinal, mid, 0, A, physical=True)
        covered = self.store.call(legacy.receive_by_old_digest, s512(A), None, A,
                                  physical=True)['covered_references']
        self.assertIn((mid, 2), {(c['manifest_id'], c['ordinal']) for c in covered})
        self.store.call(legacy.receive_ordinal, mid, 1, B, physical=True)
        self.store.call(legacy.receive_ordinal, mid, 3, C, physical=True)

        detail = self.store.call(legacy.manifest_detail, mid, physical=True)
        self.assertTrue(detail['report']['complete'])
        self.assertEqual(detail['report']['retransmit_blocks'], [])

        pub = self.publish(mid)
        cred = pub['credential']
        self.assertEqual(cred['ordinal_count'], 4)
        self.assertEqual(cred['unique_blocks'], 3)
        self.assertEqual([o['new_digest'] for o in cred['order']],
                         [digest(A), digest(B), digest(A), digest(C)])
        self.assertEqual(cred['version_signature'],
                         fingerprint([[digest(A), len(A)], [digest(B), len(B)],
                                      [digest(A), len(A)], [digest(C), len(C)]]))

        entry, data = self.store.call(reads.read_version, KEY, None, 0, None, physical=True)
        self.assertEqual(data, A + B + A + C)
        with self.store.catalog.session() as db:
            rows = db.execute('SELECT ordinal,digest FROM version_blocks WHERE version=? ORDER BY ordinal',
                              (cred['version'],)).fetchall()
            self.assertEqual([r['digest'] for r in rows],
                             [digest(A), digest(B), digest(A), digest(C)])
            self.assertEqual({r['digest'] for r in db.execute('SELECT digest FROM blocks')},
                             {digest(A), digest(B), digest(C)})
            # 已发布版本的块在可达集合中。
            self.assertIn(digest(A), reachability.live_blocks(db))

        report = self.store.call(legacy.verify_credential, cred, physical=True)
        self.assertTrue(report['valid'], report['problems'])
        self.assertTrue(all(report['checks'].values()))

        tampered = copy.deepcopy(cred)
        tampered['order'][2]['old_digest'] = s512(b'other-content')
        bad = self.store.call(legacy.verify_credential, tampered, physical=True)
        self.assertFalse(bad['valid'])
        self.assertTrue(any('摘要' in p or '签名' in p for p in bad['problems']))

    def test_staged_blocks_are_protected_from_reclaim_roots(self):
        view = self.sign(key='测试/暂存对象.bin', blocks=[block(A)])
        mid = view['manifest_id']
        self.store.call(legacy.receive_ordinal, mid, 0, A, physical=True)
        with self.store.catalog.session() as db:
            self.assertIn(digest(A), reachability.live_blocks(db))
            candidates = reachability.candidates(db, self.store.volumes)
            self.assertNotIn(digest(A), [b['digest'] for b in candidates['blocks']])

    def test_single_corrupt_block_is_reported_for_retransmit(self):
        view = self.sign(blocks=[block(D), block(E), block(F)])
        mid = view['manifest_id']
        self.store.call(legacy.receive_ordinal, mid, 0, D, physical=True)
        self.store.call(legacy.receive_ordinal, mid, 2, F, physical=True)

        corrupted = bytearray(E)
        corrupted[7] ^= 0xFF
        with self.assertRaises(Conflict) as caught:
            self.store.call(legacy.receive_ordinal, mid, 1, bytes(corrupted), physical=True)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.details['reason'], 'sha512_mismatch')
        self.assertEqual(caught.exception.details['expected_sha512'], s512(E))

        status = self.store.call(legacy.manifest_detail, mid, physical=True)
        rt = status['report']['retransmit_blocks']
        self.assertEqual([(b['old_digest'], b['reason'], b['ordinals']) for b in rt],
                         [(s512(E), 'sha512_mismatch', [1])])

        with self.assertRaises(Conflict) as blocked:
            self.publish(mid)
        self.assertEqual(blocked.exception.status, 409)
        self.assertEqual(blocked.exception.details['report']['retransmit_blocks'][0]['old_digest'],
                         s512(E))

        receipt = self.store.call(legacy.receive_ordinal, mid, 1, E, physical=True)
        self.assertFalse(receipt['duplicate'])
        pub = self.publish(mid)
        self.assertEqual(self.store.call(reads.read_version, KEY, pub['version'], 0, None,
                                         physical=True)[1], D + E + F)
        self.assertTrue(self.store.call(legacy.verify_credential, pub['credential'],
                                        physical=True)['valid'])

    def test_disk_corruption_gate_and_retransmit_repair(self):
        view = self.sign(key='测试/盘损.bin', blocks=[block(D)])
        mid = view['manifest_id']
        self.store.call(legacy.receive_ordinal, mid, 0, D, physical=True)
        path = self.store.volumes.path('primary', digest(D))
        path.write_bytes(b'corrupt-bytes-on-disk')
        with self.assertRaises(Conflict) as blocked:
            self.publish(mid)
        reason = blocked.exception.details['report']['retransmit_blocks'][0]['reason']
        self.assertEqual(reason, 'copy_corrupt')

        self.store.call(legacy.receive_ordinal, mid, 0, D, physical=True)
        pub = self.publish(mid)
        self.assertEqual(path.read_bytes(), D)
        self.assertTrue(self.store.call(legacy.verify_credential, pub['credential'],
                                        physical=True)['valid'])

    def test_same_key_update_links_versions_and_publish_is_idempotent(self):
        first = self.sign(blocks=[block(U1), block(U2)])
        mid1 = first['manifest_id']
        self.store.call(legacy.receive_ordinal, mid1, 0, U1, physical=True)
        self.store.call(legacy.receive_ordinal, mid1, 1, U2, physical=True)
        cred1 = self.publish(mid1)['credential']
        self.assertEqual(cred1['version'], 1)
        self.assertIsNone(cred1['previous_version'])
        self.assertFalse(cred1['updated'])

        second = self.sign(blocks=[block(U2), block(U3)])
        mid2 = second['manifest_id']
        self.assertEqual(second['report']['reusable_blocks'][0]['old_digest'], s512(U2))
        self.store.call(legacy.receive_ordinal, mid2, 1, U3, physical=True)
        pub2 = self.publish(mid2)
        cred2 = pub2['credential']
        self.assertEqual(cred2['version'], 2)
        self.assertEqual(cred2['previous_version'], 1)
        self.assertTrue(cred2['updated'])

        repeat = self.publish(mid2)
        self.assertTrue(repeat['idempotent'])
        self.assertEqual(repeat['credential']['credential_id'], cred2['credential_id'])
        self.assertEqual(repeat['credential']['credential_digest'], cred2['credential_digest'])

        self.assertEqual(self.store.call(reads.read_version, KEY, None, 0, None,
                                         physical=True)[1], U2 + U3)
        self.assertEqual(self.store.call(reads.read_version, KEY, 1, 0, None,
                                         physical=True)[1], U1 + U2)

        old_view = self.store.call(legacy.manifest_detail, mid1, physical=True)
        self.assertEqual([o['old_digest'] for o in old_view['receipt']['order']],
                         [s512(U1), s512(U2)])
        self.assertTrue(self.store.call(legacy.verify_credential, cred1, physical=True)['valid'])
        self.assertTrue(self.store.call(legacy.verify_credential, cred2, physical=True)['valid'])

    def test_signoff_retry_and_client_ref_conflict(self):
        body = {'key': KEY, 'blocks': [block(A), block(B)]}
        first = self.store.call(legacy.sign_manifest, body, physical=True)
        second = self.store.call(legacy.sign_manifest, body, physical=True)
        self.assertTrue(first['created'])
        self.assertFalse(second['created'])
        self.assertTrue(second['idempotent'])
        self.assertEqual(first['manifest_id'], second['manifest_id'])

        ref_body = {'key': KEY, 'client_ref': 'old-manifest-0001', 'blocks': [block(A)]}
        r1 = self.store.call(legacy.sign_manifest, ref_body, physical=True)
        r2 = self.store.call(legacy.sign_manifest, ref_body, physical=True)
        self.assertEqual(r1['manifest_id'], r2['manifest_id'])
        conflict_body = {'key': KEY, 'client_ref': 'old-manifest-0001', 'blocks': [block(B)]}
        with self.assertRaises(Conflict):
            self.store.call(legacy.sign_manifest, conflict_body, physical=True)

    def test_batch_sign_covers_a_batch_of_manifests(self):
        payload = {'manifests': [
            {'key': '批次/对象甲.bin', 'blocks': [block(A)]},
            {'key': '批次/对象乙.bin', 'blocks': [block(B), block(B)]},
        ]}
        result = self.store.call(legacy.sign_batch, payload, physical=True)
        self.assertEqual(result['count'], 2)
        ids = [m['manifest_id'] for m in result['manifests']]
        self.assertEqual(len(set(ids)), 2)
        # 整批重试幂等：同一批内容返回相同签收单。
        again = self.store.call(legacy.sign_batch, payload, physical=True)
        self.assertEqual([m['manifest_id'] for m in again['manifests']], ids)
        self.assertTrue(all(m['idempotent'] for m in again['manifests']))
        # 列表入口可按键过滤。
        listed = self.store.call(legacy.list_manifests, '批次/对象乙.bin')
        self.assertEqual([m['key'] for m in listed], ['批次/对象乙.bin'])

    def test_manifest_validation(self):
        with self.assertRaises(VaultError):
            self.sign(blocks=[{'digest': 'a' * 64, 'size': 10}])  # 不是 SHA-512
        with self.assertRaises(VaultError):
            self.sign(blocks=[{'digest': 'a' * 128, 'size': 256 * 1024 + 1}])  # 超块上限
        with self.assertRaises(VaultError):
            self.sign(blocks=[{'ordinal': 0, 'digest': 'a' * 128, 'size': 10},
                              {'ordinal': 2, 'digest': 'b' * 128, 'size': 10}])  # 序号不连续
        with self.assertRaises(VaultError):
            self.sign(blocks=[block(A)], algorithm='sha256')  # 通道只收 SHA-512

    def test_abort_closes_channel_and_drops_staged_protection(self):
        view = self.sign(key='测试/中止.bin', blocks=[block(A)])
        mid = view['manifest_id']
        self.store.call(legacy.receive_ordinal, mid, 0, A, physical=True)
        result = self.store.call(legacy.abort_manifest, mid, write=True)
        self.assertEqual(result['status'], 'aborted')
        with self.assertRaises(Conflict):
            self.store.call(legacy.receive_ordinal, mid, 0, A, physical=True)
        with self.store.catalog.session() as db:
            self.assertNotIn(digest(A), reachability.live_blocks(db))
        # 已发布清单不可中止。
        view2 = self.sign(key='测试/已发布.bin', blocks=[block(B)])
        self.store.call(legacy.receive_ordinal, view2['manifest_id'], 0, B, physical=True)
        self.publish(view2['manifest_id'])
        with self.assertRaises(Conflict):
            self.store.call(legacy.abort_manifest, view2['manifest_id'], write=True)

    def test_offline_self_verification_chain(self):
        view = self.sign(blocks=[block(A)])
        self.store.call(legacy.receive_ordinal, view['manifest_id'], 0, A, physical=True)
        cred = self.publish(view['manifest_id'])['credential']
        report = legacy.verify_credential(None, None, cred)
        self.assertTrue(report['valid'], report['problems'])
        self.assertEqual(report['scope'], 'self')
        broken = json.loads(json.dumps(cred))
        broken['block_root'] = '0' * 64
        self.assertFalse(legacy.verify_credential(None, None, broken)['valid'])

    def test_reclaim_can_collect_superseded_legacy_content(self):
        # 同键两版：v1=[P,Q]，v2=[Q,R]；Q 跨版复用，P 随旧版无根。
        P, Q, R = b'reclaim-p-' * 100, b'reclaim-q-' * 100, b'reclaim-r-' * 100
        key = '测试/回收组合.bin'
        m1 = self.sign(key=key, blocks=[block(P), block(Q)])
        self.store.call(legacy.receive_ordinal, m1['manifest_id'], 0, P, physical=True)
        self.store.call(legacy.receive_ordinal, m1['manifest_id'], 1, Q, physical=True)
        v1 = self.publish(m1['manifest_id'])['version']

        m2 = self.sign(key=key, blocks=[block(Q), block(R)])
        self.store.call(legacy.receive_ordinal, m2['manifest_id'], 1, R, physical=True)
        v2 = self.publish(m2['manifest_id'])['version']
        self.assertEqual((v1, v2), (1, 2))

        plan = self.store.call(reclaim.plan, physical=True)
        self.assertIn(v1, plan['versions'])
        self.assertNotIn(v2, plan['versions'])
        candidate_digests = {b['digest'] for b in plan['blocks']}
        self.assertIn(digest(P), candidate_digests)
        self.assertNotIn(digest(Q), candidate_digests)
        self.assertNotIn(digest(R), candidate_digests)

        applied = self.store.call(reclaim.sweep, plan['id'], physical=True)
        self.assertEqual(applied['state'], 'applied')
        # 当前版本内容完整可读，跨版复用块 Q 的物理文件仍在。
        self.assertEqual(self.store.call(reads.read_version, key, None, 0, None,
                                         physical=True)[1], Q + R)
        self.assertTrue(self.store.volumes.path('primary', digest(Q)).exists())
        self.assertFalse(self.store.volumes.path('primary', digest(P)).exists())
        # 旧清单的签收顺序与双身份映射作为审计记录仍可追溯。
        old_view = self.store.call(legacy.manifest_detail, m1['manifest_id'], physical=True)
        self.assertEqual([o['old_digest'] for o in old_view['receipt']['order']],
                         [s512(P), s512(Q)])
        with self.store.catalog.session() as db:
            self.assertIsNotNone(db.execute(
                'SELECT old_digest FROM legacy_identities WHERE old_digest=?',
                (s512(P),)).fetchone())


class LegacyHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='lithvault-legacy-http-')
        self.store = Store(Layout.at(Path(self._tmp.name)))

        class Quiet(Handler):
            def log_message(self, *_):
                pass

        class LocalServer(Server):
            def __init__(self, address, store):
                self.store = store
                ThreadingHTTPServer.__init__(self, address, Quiet)

        self.server = LocalServer(('127.0.0.1', 0), self.store)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={'poll_interval': .05}, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.port}/api'

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self._tmp.cleanup()

    def request(self, path, body=None, method='GET', expected=200):
        headers = {}
        data = None
        if isinstance(body, dict):
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        req = Request(self.base + path, data=data, method=method, headers=headers)
        try:
            response = urlopen(req, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            self.assertEqual(response.code, expected, (path, response.code, raw[:400]))
            if response.headers.get_content_type() == 'application/json':
                return json.loads(raw)
            return raw

    def test_http_end_to_end(self):
        manifest = self.request('/legacy/manifests',
                                {'key': 'HTTP/通道对象.bin', 'blocks': [block(A), block(A)]},
                                method='POST', expected=201)
        mid = manifest['manifest_id']
        self.assertTrue(manifest['report']['repeated_references'])

        receipt = self.request(f'/legacy/manifests/{mid}/parts/0', A, method='PUT')
        self.assertEqual(receipt['sha256'], digest(A))
        # 重复序号 1 用按摘要入口一次覆盖。
        digest_receipt = self.request(f'/legacy/blocks/{s512(A)}', A, method='PUT')
        self.assertEqual(len(digest_receipt['covered_references']), 2)

        detail = self.request(f'/legacy/manifests/{mid}')
        self.assertTrue(detail['report']['complete'])

        pub = self.request(f'/legacy/manifests/{mid}/publish', None, method='POST')
        cred = pub['credential']
        self.assertEqual(pub['version'], cred['version'])

        verified = self.request('/legacy/credentials/verify', cred, method='POST')
        self.assertTrue(verified['valid'], verified['problems'])

        fetched = self.request(f'/legacy/manifests/{mid}/credential')
        self.assertEqual(fetched['credential_id'], cred['credential_id'])
        by_id = self.request(f"/legacy/credentials/{cred['credential_id']}")
        self.assertEqual(by_id['credential_digest'], cred['credential_digest'])

        content = self.request('/objects/content?' +
                               urlencode({'key': 'HTTP/通道对象.bin', 'version': cred['version']}))
        self.assertEqual(content, A + A)

        # 未知清单 404；错误路由 404。
        self.request('/legacy/manifests/' + 'f' * 32, expected=404)
        self.request('/legacy/nope', expected=404)

    def test_http_corrupt_upload_returns_details(self):
        manifest = self.request('/legacy/manifests',
                                {'key': 'HTTP/坏块.bin', 'blocks': [block(E)]},
                                method='POST', expected=201)
        mid = manifest['manifest_id']
        bad = bytearray(E)
        bad[3] ^= 0xFF
        error = self.request(f'/legacy/manifests/{mid}/parts/0', bytes(bad),
                             method='PUT', expected=409)
        self.assertEqual(error['details']['reason'], 'sha512_mismatch')
        blocked = self.request(f'/legacy/manifests/{mid}/publish', None, method='POST',
                               expected=409)
        self.assertEqual(blocked['details']['report']['retransmit_blocks'][0]['old_digest'],
                         s512(E))


if __name__ == '__main__':
    unittest.main(verbosity=2)
