"""输入校验与场景装载测试。"""
import unittest

from mirrorplan.errors import PlanInputError
from mirrorplan.models import ObjectSpec, PlanRequest
from mirrorplan.planner import build_plan
from mirrorplan.scenario import build_scenario_file, make_request, materialize, restore_permissions
from tests.lab import Lab


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.d1 = self.lab.block('d1', 10)

    def tearDown(self):
        self.lab.close()

    def test_weight_must_be_positive_int(self):
        with self.assertRaises(PlanInputError):
            self.lab.spec('x', 0, [self.d1])
        with self.assertRaises(PlanInputError):
            self.lab.spec('x', True, [self.d1])

    def test_budget_non_negative(self):
        spec = self.lab.spec('x', 1, [self.d1])
        PlanRequest.create([spec], 0)
        with self.assertRaises(PlanInputError):
            PlanRequest.create([spec], -1)

    def test_duplicate_object_rejected(self):
        spec = self.lab.spec('x', 1, [self.d1])
        with self.assertRaises(PlanInputError):
            PlanRequest.create([spec, spec], 10)

    def test_duplicate_blocks_in_object_dedup(self):
        spec = ObjectSpec.create('x', 1, [self.d1, self.d1], self.lab.sizes)
        self.assertEqual(spec.blocks, (self.d1,))

    def test_bad_digest_rejected(self):
        with self.assertRaises(PlanInputError):
            ObjectSpec.create('x', 1, ['not-a-digest'], self.lab.sizes)


class ScenarioLoaderTests(unittest.TestCase):
    def test_small_scenario_loads_and_request_matches(self):
        data = build_scenario_file('examples/scenarios/small_optimal.json')
        import tempfile
        with tempfile.TemporaryDirectory() as workdir:
            layout, blocks = materialize(data, workdir)
            request = make_request(data, blocks)
            self.assertEqual(request.budget, 150)
            self.assertEqual(len(request.objects), 4)
            plan = build_plan(request, layout)
            self.assertTrue(plan.proven_optimal)
            self.assertEqual(plan.recovered_weight, 130)

    def test_shared_scenario_flags_unreadable_block(self):
        data = build_scenario_file('examples/scenarios/shared_drift.json')
        import tempfile
        with tempfile.TemporaryDirectory() as workdir:
            layout, blocks = materialize(data, workdir)
            request = make_request(data, blocks)
            plan = build_plan(request, layout)
            self.assertTrue(any(row['reason'] == 'primary_bad_block'
                                for row in plan.rejected))
            restore_permissions(workdir)


if __name__ == '__main__':
    unittest.main()
