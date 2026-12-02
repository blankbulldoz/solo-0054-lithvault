"""差量多卷交付与离线恢复的端到端验证（不依赖 HTTP）。

用同一仓的两次检查点构造题目要求的四种情形：
- 旧介质只含 before 的两个完整对象（部分完整对象）；
- 甲对象字节不变、仅改变分块边界（old-rechunk，不运输块）；
- 乙对象沿用旧介质中同边界的共享块 Y（old-slice），并与丁对象共用新块 S；
- S 被装箱到单独一卷，而两个引用对象的其余块落在另外两卷（跨卷共享）；
- 卷上限按整文件（含随卷索引）核算；
- 卷乱序到达、缺卷拒绝交付、峰值空间预算。
"""
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lithvault import checkpoints, delta, reads, uploads
from lithvault.config import Layout
from lithvault.identity import digest
from lithvault.store import Store

KA = '机房/台账甲.bin'
KB = '机房/台账乙.bin'
KC = '机房/台账丙.bin'
KD = '机房/台账丁.bin'

A_OLD_PARTS = [b'alpha-block-' * 200, b'shared-block-' * 300, b'zeta-block-' * 150]
Y = A_OLD_PARTS[1]
W = b'beta-tail-' * 200
Q = b'only-old-c-' * 200
S = b'cross-share-' * 400
NB = b'new-beta-piece-' * 200
D1 = b'delta-one-piece-' * 150
D2 = b'delta-two-piece-' * 120

A_OLD = b''.join(A_OLD_PARTS)
# 甲对象字节完全不变，按新边界重新切分（2000/2950/3000）。
_CUTS = [0, 2000, 4950, len(A_OLD)]
A_NEW_PARTS = [A_OLD[_CUTS[i]:_CUTS[i + 1]] for i in range(3)]
KB_NEW = [Y, S, NB]
KD_NEW = [D1, S, D2]

CAP = 5600
# 该常量下的确定性装箱布局（首次适应 + 索引帧长核算）。
VOL_OF = {digest(D1): 1, digest(D2): 1, digest(S): 2, digest(NB): 3}


def publish_pieces(store, key, pieces):
    session = store.call(uploads.open_session, key, len(pieces), write=True)['id']
    for ordinal, data in enumerate(pieces):
        store.call(uploads.stage, session, ordinal, data, physical=True)
    return store.call(uploads.publish, session, physical=True)['version']


class DeltaDeliveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='lithvault-delta-test-')
        self.root = Path(self._tmp.name)
        self.store = Store(Layout.at(self.root))
        self.a0 = publish_pieces(self.store, KA, A_OLD_PARTS)
        self.b0 = publish_pieces(self.store, KB, [Y, W])
        self.c0 = publish_pieces(self.store, KC, [Q])
        self.before = self.store.call(checkpoints.freeze, 'r001-旧检查点', write=True)['id']
        self.olddir = self.root / 'old-media'
        with self.store.catalog.session() as db:
            exported = delta.export_old_media(db, self.store.volumes, self.before,
                                              str(self.olddir), keys=[KA, KB])
        self.assertEqual({o['key'] for o in exported['objects']}, {KA, KB})

        self.a1 = publish_pieces(self.store, KA, A_NEW_PARTS)
        self.b1 = publish_pieces(self.store, KB, KB_NEW)
        self.d1 = publish_pieces(self.store, KD, KD_NEW)
        self.store.call(__import__('lithvault.versioning', fromlist=['remove']).remove,
                        KC, self.c0, write=True)
        self.after = self.store.call(checkpoints.freeze, 'r001-新检查点', write=True)['id']

        self.deliv = self.root / 'delivery'
        self.manifest = self.store.call(
            delta.create_delivery, self.before, self.after,
            str(self.olddir), str(self.deliv), CAP, physical=True)

    def tearDown(self):
        self._tmp.cleanup()

    def copy_volumes(self, target: Path, numbers=None, shuffled=False):
        target.mkdir(parents=True, exist_ok=True)
        records = list(self.manifest['volumes'])
        if numbers is not None:
            records = [v for v in records if v['number'] in numbers]
        if shuffled:
            records = list(reversed(records))
        paths = []
        for record in records:
            dest = target / f'recv-{record["number"]}-{record["index_sha256"][:8]}{delta.VOLUME_SUFFIX}'
            shutil.copy2(self.deliv / record['file'], dest)
            paths.append(dest)
        return paths

    # -- 规划与共享 ---------------------------------------------------------

    def test_plan_covers_rechunk_and_old_slices(self):
        objs = {o['key']: o for o in self.manifest['objects']}
        self.assertEqual(objs[KA]['coverage'], 'old-rechunk')
        self.assertTrue(all(b['origin'] == 'old' for b in objs[KA]['blocks']))
        self.assertEqual([b['source']['kind'] for b in objs[KA]['blocks']],
                         ['old-rechunk'] * 3)

        kb = {b['digest']: b for b in objs[KB]['blocks']}
        self.assertEqual(kb[digest(Y)]['origin'], 'old')
        self.assertEqual(kb[digest(Y)]['source']['kind'], 'old-slice')
        self.assertEqual(kb[digest(S)]['origin'], 'ship')
        self.assertEqual(kb[digest(NB)]['origin'], 'ship')
        self.assertEqual(self.manifest['stats']['ship_blocks'], 4)
        self.assertEqual(self.manifest['stats']['old_blocks'], 4)
        self.assertEqual(self.manifest['stats']['ship_bytes'],
                         len(D1) + len(D2) + len(S) + len(NB))

    def test_shared_block_packed_once_and_crosses_volumes(self):
        loc = self.manifest['block_location']
        self.assertEqual(loc[digest(S)], VOL_OF[digest(S)])
        # 共享块在整个交付中只出现一次（去重）。
        appearances = [v['number'] for v in self.manifest['volumes']
                      if digest(S) in v['blocks']]
        self.assertEqual(appearances, [VOL_OF[digest(S)]])
        # 两个引用对象的其余运输块都在别的卷上。
        self.assertNotEqual(loc[digest(NB)], loc[digest(S)])
        self.assertNotEqual(loc[digest(D1)], loc[digest(S)])
        self.assertNotEqual(loc[digest(D2)], loc[digest(S)])
        self.assertEqual([v['number'] for v in self.manifest['volumes']], [1, 2, 3])

    # -- 卷上限含索引 -------------------------------------------------------

    def test_hard_cap_includes_per_volume_index(self):
        for record in self.manifest['volumes']:
            volume = delta.read_volume(self.deliv / record['file'])
            self.assertLessEqual(volume.size, CAP)
            self.assertEqual(volume.size,
                             delta.PREFIX_BYTES + record['header_bytes'] + record['payload_bytes'])
            self.assertEqual(volume.header['index_sha256'], record['index_sha256'])
            self.assertGreater(record['header_bytes'], 100)  # 随卷索引确实占字节
        # 只按载荷算得下、加上索引帧就放不下的上限必须被拒绝。
        too_small = self.root / 'cap-too-small'
        with self.assertRaises(delta.DeltaError):
            self.store.call(delta.create_delivery, self.before, self.after,
                            str(self.olddir), str(too_small), len(S) + 200, physical=True)
        self.assertFalse(too_small.exists() and any(too_small.iterdir()))
        # 留出索引余量后成功，且每卷仍不越上限。
        roomy = self.root / 'cap-roomy'
        other = self.store.call(delta.create_delivery, self.before, self.after,
                                 str(self.olddir), str(roomy), len(S) + 1024, physical=True)
        for record in other['volumes']:
            self.assertLessEqual(record['bytes'], len(S) + 1024)

    # -- 乱序到达 + 完整恢复 -----------------------------------------------

    def test_out_of_order_verify_and_recover(self):
        incoming = self.root / 'incoming'
        paths = self.copy_volumes(incoming, shuffled=True)
        shuffled_paths = [paths[2], paths[0], paths[1]]
        scanned = delta.scan_paths(shuffled_paths)
        self.assertEqual(set(scanned), {1, 2, 3})

        report = delta.verify_delivery(str(self.deliv), str(self.olddir), str(incoming))
        self.assertTrue(report['ready'], json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['volumes_received'], [1, 2, 3])
        self.assertEqual(report['counts']['objects_verified'], 3)
        for obj in report['objects']:
            self.assertEqual(obj['status'], 'verified', obj['key'])

        recovered = self.root / 'recovered'
        receipt = delta.recover_delivery(
            str(self.deliv), str(self.olddir), str(recovered), str(incoming),
            space_budget=report['peak_space']['projected_peak_new_bytes'])
        self.assertEqual(receipt['checkpoint']['id'], self.after)
        self.assertTrue((recovered / 'recovery-receipt.json').is_file())

        rec = Store(Layout.at(recovered))
        with rec.catalog.session() as db:
            row = db.execute('SELECT name,status FROM checkpoints WHERE id=?',
                             (self.after,)).fetchone()
            self.assertEqual((row['name'], row['status']), ('r001-新检查点', 'active'))
            keys = {r['key'] for r in checkpoints.items(db, self.after)}
            self.assertEqual(keys, {KA, KB, KD})
            cases = [(KA, self.a1, A_OLD),
                     (KB, self.b1, b''.join(KB_NEW)),
                     (KD, self.d1, b''.join(KD_NEW))]
            for key, version, expected in cases:
                entry, data = reads.read_version(db, rec.volumes, key, version)
                self.assertEqual(entry['id'], version)
                self.assertEqual(data, expected)
                self.assertEqual(digest(data), digest(expected))
            self.assertEqual(rec.volumes.probe('primary', digest(S)).state, 'valid')
            self.assertEqual(rec.volumes.probe('primary', digest(A_NEW_PARTS[0])).state, 'valid')

        observed = receipt['peak_space']['observed']
        self.assertGreaterEqual(observed['vault_bytes'],
                                report['peak_space']['vault_blocks_bytes'])
        self.assertEqual(observed['coexist_bytes'],
                         observed['vault_bytes'] + observed['volume_bytes'])

    # -- 缺卷 ---------------------------------------------------------------

    def test_missing_volume_blocks_delivery_and_names_gap(self):
        # 缺第 3 卷（NB 所在卷）：只有乙对象受影响。
        missing_nb = self.root / 'missing-nb'
        self.copy_volumes(missing_nb, numbers={1, 2})
        report = delta.verify_delivery(str(self.deliv), str(self.olddir), str(missing_nb))
        self.assertFalse(report['ready'])
        self.assertEqual(report['missing_volumes'], [3])
        gaps = {u['digest']: u for u in report['unresolved']}
        self.assertIn(digest(NB), gaps)
        self.assertEqual(gaps[digest(NB)]['needed_by'], [KB])
        kb_report = next(o for o in report['objects'] if o['key'] == KB)
        self.assertEqual(kb_report['status'], 'incomplete')
        kd_report = next(o for o in report['objects'] if o['key'] == KD)
        self.assertEqual(kd_report['status'], 'verified')

        bad_out = self.root / 'recovered-missing'
        with self.assertRaises(delta.DeliveryIncomplete) as ctx:
            delta.recover_delivery(str(self.deliv), str(self.olddir),
                                   str(bad_out), str(missing_nb))
        self.assertEqual(ctx.exception.report['missing_volumes'], [3])
        self.assertFalse(bad_out.exists())

        # 缺共享块 S 所在的第 2 卷：乙、丁两个对象同时不可交付。
        missing_share = self.root / 'missing-share'
        self.copy_volumes(missing_share, numbers={1, 3})
        report2 = delta.verify_delivery(str(self.deliv), str(self.olddir), str(missing_share))
        self.assertEqual(report2['missing_volumes'], [2])
        shared_gap = next(u for u in report2['unresolved'] if u['digest'] == digest(S))
        self.assertEqual(set(shared_gap['needed_by']), {KB, KD})
        bad_out2 = self.root / 'recovered-missing-share'
        with self.assertRaises(delta.DeliveryIncomplete):
            delta.recover_delivery(str(self.deliv), str(self.olddir),
                                   str(bad_out2), str(missing_share))
        self.assertFalse(bad_out2.exists())

    # -- 峰值空间预算 -------------------------------------------------------

    def test_space_budget_rejects_before_materializing(self):
        incoming = self.root / 'incoming-budget'
        self.copy_volumes(incoming, shuffled=True)
        report = delta.verify_delivery(str(self.deliv), str(self.olddir), str(incoming))
        too_small_out = self.root / 'recovered-budget'
        with self.assertRaises(delta.SpaceBudgetExceeded):
            delta.recover_delivery(str(self.deliv), str(self.olddir),
                                   str(too_small_out), str(incoming), space_budget=1)
        self.assertFalse(too_small_out.exists())
        self.assertGreater(report['peak_space']['projected_peak_new_bytes'], 1)

    # -- CLI ----------------------------------------------------------------

    def test_cli_verify_exit_codes(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = delta.main(['verify', '--delivery', str(self.deliv),
                               '--old-media', str(self.olddir)])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(buf.getvalue())['ready'])

        missing = self.root / 'cli-missing'
        self.copy_volumes(missing, numbers={1, 2})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = delta.main(['verify', '--delivery', str(self.deliv),
                               '--old-media', str(self.olddir),
                               '--incoming', str(missing)])
        self.assertEqual(code, 3)
        self.assertFalse(json.loads(buf.getvalue())['ready'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
