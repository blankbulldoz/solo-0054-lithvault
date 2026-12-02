"""执行器测试：执行前核验、预算复核、漂移重规划、严格拒绝、幂等与恢复核验。"""
import json
import unittest

from mirrorplan.errors import BudgetExceededError, PlanStaleError
from mirrorplan.executor import apply_plan
from mirrorplan.models import VALID, block_path, probe_block
from mirrorplan.planner import build_plan
from mirrorplan.recovery import verify_recovery
from tests.lab import Lab


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.s1 = self.lab.block('s1', 60)
        self.s2 = self.lab.block('s2', 40)
        self.p1 = self.lab.block('p1', 30)
        for digest in (self.s1, self.s2, self.p1):
            self.lab.put_primary(digest)
        self.specs = [
            self.lab.spec('O1', 80, [self.s1, self.s2]),
            self.lab.spec('O2', 50, [self.s1, self.p1]),
        ]

    def tearDown(self):
        self.lab.close()

    def test_apply_copies_union_and_verifies_mirror_only(self):
        request = self.lab.request(self.specs, 200)
        plan = build_plan(request, self.lab.layout())
        result = apply_plan(plan, self.lab.layout())
        self.assertEqual(result.state, 'applied')
        self.assertEqual(set(result.copied_blocks), {self.s1, self.s2, self.p1})
        self.assertEqual(result.write_bytes, 130)
        for digest in (self.s1, self.s2, self.p1):
            self.assertEqual(probe_block(self.lab.mirror, digest)[0], VALID)
        report = verify_recovery(self.lab.layout(), self.specs)
        self.assertTrue(all(row['recoverable_from_mirror'] for row in report['objects']))
        self.assertEqual(report['recovered_weight'], 130)

    def test_reapply_is_idempotent_noop(self):
        plan = build_plan(self.lab.request(self.specs, 200), self.lab.layout())
        first = apply_plan(plan, self.lab.layout())
        second = apply_plan(plan, self.lab.layout())
        self.assertEqual(second.state, 'noop')
        self.assertEqual(second.copied_blocks, [])
        self.assertEqual(second.write_bytes, 0)
        self.assertEqual(second.recovered_weight, first.recovered_weight)

    def test_strict_mode_rejects_drift(self):
        plan = build_plan(self.lab.request(self.specs, 200), self.lab.layout())
        # 预览后 s2 在主盘损坏。
        path = block_path(self.lab.primary, self.s2)
        path.write_bytes(b'broken-bytes!!')
        with self.assertRaises(PlanStaleError) as ctx:
            apply_plan(plan, self.lab.layout(), strict=True)
        self.assertTrue(any(change['digest'] == self.s2 for change in ctx.exception.changes))
        # 严格模式不得写入任何新块。
        self.assertEqual(probe_block(self.lab.mirror, self.s2)[0], 'missing')

    def test_drift_triggers_replan_and_new_result_is_executable(self):
        plan = build_plan(self.lab.request(self.specs, 200), self.lab.layout())
        path = block_path(self.lab.primary, self.s2)
        path.write_bytes(b'broken-bytes!!')
        result = apply_plan(plan, self.lab.layout())
        self.assertEqual(result.state, 'replanned_applied')
        self.assertEqual(len(result.drift_changes), 1)
        # O1 依赖损坏的 s2，重规划后应被剔除；O2 仍可完整恢复。
        self.assertNotIn('O1', result.replan['selected'])
        self.assertIn('O2', result.replan['selected'])
        self.assertEqual(result.recovered_weight, 50)
        report = verify_recovery(self.lab.layout(), self.specs)
        statuses = {row['oid']: row['recoverable_from_mirror'] for row in report['objects']}
        self.assertFalse(statuses['O1'])
        self.assertTrue(statuses['O2'])

    def test_mirror_gain_after_preview_is_free_in_replan(self):
        plan = build_plan(self.lab.request(self.specs, 200), self.lab.layout())
        # 预览后别的运维把 s1 同步到镜像，重规划实写应减少 60。
        self.lab.put_mirror(self.s1)
        result = apply_plan(plan, self.lab.layout())
        self.assertEqual(result.state, 'replanned_applied')
        self.assertEqual(result.write_bytes, 70)  # 只剩 s2 + p1

    def test_budget_shortfall_aborts_before_writing(self):
        plan = build_plan(self.lab.request(self.specs, 200), self.lab.layout())
        # 把镜像盘伪装成空间不足：直接改写计划预算后重扫仍会发现超预算。
        object.__setattr__(plan, 'budget', 10)
        with self.assertRaises(BudgetExceededError):
            apply_plan(plan, self.lab.layout())
        # 没有留下部分写入。
        for digest in (self.s1, self.s2, self.p1):
            self.assertEqual(probe_block(self.lab.mirror, digest)[0], 'missing')

    def test_plan_roundtrip_json(self):
        plan = build_plan(self.lab.request(self.specs, 200), self.lab.layout())
        cloned = type(plan).from_dict(json.loads(plan.to_json()))
        self.assertEqual(cloned.plan_id, plan.plan_id)
        self.assertEqual(cloned.object_blocks, plan.object_blocks)
        result = apply_plan(cloned, self.lab.layout())
        self.assertEqual(result.recovered_weight, 130)

    def test_layout_mismatch_rejected(self):
        plan = build_plan(self.lab.request(self.specs, 200), self.lab.layout())
        other = Lab()
        try:
            with self.assertRaises(PlanStaleError):
                apply_plan(plan, other.layout())
        finally:
            other.close()


if __name__ == '__main__':
    unittest.main()
