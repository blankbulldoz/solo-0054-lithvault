"""求解器与规划器核心测试：精确最优、贪心对照、上界合法性、原因标注。"""
import unittest

from mirrorplan.planner import build_plan, weight_order_comparison
from mirrorplan.solver import (ExactLimit, _Instance, charge_upper_bound,
                               fractional_knapsack, greedy_density, solve_exact)
from tests.lab import Lab


def brute_force(lab, specs, budget, mirror_digests):
    """独立暴力枚举：2^n 个子集逐个核算并集成本，作为精确最优的对照。"""
    sizes = lab.sizes
    n = len(specs)
    best_weight, best_set = 0, ()
    for mask in range(1 << n):
        chosen = [specs[i] for i in range(n) if mask & (1 << i)]
        union = set()
        for spec in chosen:
            union.update(spec.blocks)
        cost = sum(sizes[b] for b in union if b not in mirror_digests)
        weight = sum(spec.weight for spec in chosen)
        if cost <= budget and weight > best_weight:
            best_weight, best_set = weight, tuple(s.oid for s in chosen)
    return best_weight, best_set


class ExactOptimalTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()

    def tearDown(self):
        self.lab.close()

    def test_small_matches_brute_force_and_beats_weight_order(self):
        # 与 examples/scenarios/small_optimal.json 同构的小样本。
        s1 = self.lab.block('s1', 100)
        s2 = self.lab.block('s2', 40)
        a = self.lab.block('a', 30)
        b = self.lab.block('b', 50)
        c = self.lab.block('c', 60)
        for digest in (s1, s2, a, b, c):
            self.lab.put_primary(digest)
        specs = [
            self.lab.spec('A', 100, [s1, a]),
            self.lab.spec('B', 90, [s1, b]),
            self.lab.spec('C', 70, [s2, c]),
            self.lab.spec('D', 60, [s2, a]),
        ]
        request = self.lab.request(specs, 150)
        plan = build_plan(request, self.lab.layout())

        # 1) 精确模式且与独立暴力枚举一致。
        self.assertEqual(plan.mode, 'exact')
        self.assertTrue(plan.proven_optimal)
        best_weight, best_set = brute_force(self.lab, specs, 150, set())
        self.assertEqual(plan.recovered_weight, best_weight)
        self.assertEqual(set(plan.selected), set(best_set))
        self.assertEqual(plan.recovered_weight, 130)
        self.assertEqual(plan.bound_gap, 0)

        # 2) 逐权重放置与联合挑选的实际恢复结果不同。
        comparison = weight_order_comparison(request, self.lab.layout())
        self.assertNotEqual(comparison['weight_order']['recovered_weight'],
                            comparison['joint']['recovered_weight'])
        self.assertEqual(comparison['weight_order']['recovered_weight'], 100)
        self.assertEqual(comparison['joint']['recovered_weight'], 130)

    def test_shared_blocks_charged_once(self):
        big = self.lab.block('big', 100)
        x = self.lab.block('x', 20)
        y = self.lab.block('y', 20)
        self.lab.put_primary(big)
        self.lab.put_primary(x)
        self.lab.put_primary(y)
        specs = [self.lab.spec('O1', 50, [big, x]),
                 self.lab.spec('O2', 40, [big, y])]
        plan = build_plan(self.lab.request(specs, 140), self.lab.layout())
        # 共享的 big 只写一次：100+20+20=140，两个对象都能入选。
        self.assertEqual(plan.write_bytes, 140)
        self.assertEqual(len(plan.write_blocks), 3)
        self.assertEqual(plan.recovered_weight, 90)

    def test_mirror_present_blocks_are_free(self):
        free = self.lab.block('free', 80)
        paid = self.lab.block('paid', 30)
        self.lab.put_primary(free)
        self.lab.put_primary(paid)
        self.lab.put_mirror(free)
        specs = [self.lab.spec('O', 40, [free, paid])]
        plan = build_plan(self.lab.request(specs, 30), self.lab.layout())
        self.assertEqual(plan.write_bytes, 30)
        self.assertEqual(plan.selected, ['O'])
        actions = {row['digest']: row['action'] for row in plan.block_actions}
        self.assertEqual(actions[free], 'present')
        self.assertEqual(actions[paid], 'copy')

    def test_already_mirrored_object_counts_without_budget(self):
        d1 = self.lab.block('d1', 50)
        d2 = self.lab.block('d2', 50)
        self.lab.put_primary(d1)
        self.lab.put_primary(d2)
        self.lab.put_mirror(d1)
        self.lab.put_mirror(d2)
        specs = [self.lab.spec('kept', 77, [d1, d2])]
        plan = build_plan(self.lab.request(specs, 0), self.lab.layout())
        self.assertEqual(plan.already_mirrored, ['kept'])
        self.assertEqual(plan.recovered_weight, 77)
        self.assertEqual(plan.write_bytes, 0)
        self.assertEqual(plan.selected, [])

    def test_bad_primary_block_rejects_object_with_reason(self):
        bad = self.lab.block('bad', 40)
        ok = self.lab.block('ok', 40)
        self.lab.put_primary(bad, 'unreadable')
        self.lab.put_primary(ok)
        specs = [self.lab.spec('victim', 99, [bad, ok]),
                 self.lab.spec('safe', 10, [ok])]
        plan = build_plan(self.lab.request(specs, 100), self.lab.layout())
        self.assertEqual(plan.selected, ['safe'])
        self.assertEqual(plan.rejected[0]['oid'], 'victim')
        self.assertEqual(plan.rejected[0]['reason'], 'primary_bad_block')
        blocked = [row for row in plan.block_actions if row['action'] == 'blocked']
        self.assertEqual([row['digest'] for row in blocked], [bad])

    def test_corrupt_primary_also_treated_as_bad(self):
        bad = self.lab.block('bad', 40)
        self.lab.put_primary(bad, 'corrupt')
        specs = [self.lab.spec('victim', 99, [bad])]
        plan = build_plan(self.lab.request(specs, 100), self.lab.layout())
        self.assertEqual(plan.rejected[0]['reason'], 'primary_bad_block')

    def test_missing_everywhere_is_rejected_distinctly(self):
        ghost = self.lab.block('ghost', 40)  # 两边都不写文件
        specs = [self.lab.spec('ghost-obj', 5, [ghost])]
        plan = build_plan(self.lab.request(specs, 100), self.lab.layout())
        self.assertEqual(plan.rejected[0]['reason'], 'block_missing_everywhere')

    def test_budget_rejection_reports_costs(self):
        big = self.lab.block('big', 200)
        self.lab.put_primary(big)
        specs = [self.lab.spec('heavy', 80, [big])]
        plan = build_plan(self.lab.request(specs, 100), self.lab.layout())
        self.assertEqual(plan.selected, [])
        self.assertEqual(plan.not_chosen[0]['reason'], 'budget_insufficient')
        self.assertEqual(plan.not_chosen[0]['detail']['full_write_cost'], 200)
        self.assertFalse(plan.not_chosen[0]['detail']['fits_budget_alone'])


class BoundAndHeuristicTests(unittest.TestCase):
    def test_fractional_knapsack_bounds_integral(self):
        # 普通背包：分数解 >= 整数最优。
        self.assertGreaterEqual(fractional_knapsack([(60, 100), (50, 80)], 100), 60)
        self.assertEqual(fractional_knapsack([(10, 0)], 0), 10)

    def _shared_instance(self):
        lab = Lab()
        shared = lab.block('shared', 60)
        p1 = lab.block('p1', 30)
        p2 = lab.block('p2', 30)
        for digest in (shared, p1, p2):
            lab.put_primary(digest)
        specs = [lab.spec('O1', 50, [shared, p1]), lab.spec('O2', 40, [shared, p2])]
        request = lab.request(specs, 90)
        plan = build_plan(request, lab.layout())
        instance = _Instance(specs, lab.sizes, set(), 90)
        return lab, plan, instance

    def test_charge_bound_is_valid(self):
        lab, plan, instance = self._shared_instance()
        bound = charge_upper_bound(instance)
        # 上界必须同时盖住启发式结果与真实最优（这里枚举可行）。
        best_set, _nodes, truncated = solve_exact(instance, ExactLimit())
        self.assertFalse(truncated)
        exact_weight = sum(instance.weights[i] for i in best_set)
        self.assertGreaterEqual(bound, exact_weight)
        self.assertGreaterEqual(bound, plan.recovered_weight)
        lab.close()

    def test_heuristic_mode_flags_non_optimal(self):
        lab = Lab()
        blocks = [lab.block(f'b{i}', 10) for i in range(26)]
        for digest in blocks:
            lab.put_primary(digest)
        specs = [lab.spec(f'O{i}', 10 + i, [blocks[i], blocks[(i + 1) % 26]])
                 for i in range(26)]
        request = lab.request(specs, 100, exact_limit=10)
        plan = build_plan(request, lab.layout())
        self.assertEqual(plan.mode, 'heuristic')
        self.assertFalse(plan.proven_optimal)
        self.assertGreaterEqual(plan.upper_bound, plan.recovered_weight)
        self.assertGreater(plan.bound_gap, -1)
        self.assertIn('不能视为已证实最优', plan.note)
        lab.close()

    def test_greedy_density_never_exceeds_budget(self):
        lab = Lab()
        blocks = [lab.block(f'b{i}', 15) for i in range(12)]
        for digest in blocks:
            lab.put_primary(digest)
        specs = [lab.spec(f'O{i}', 5 + i * 3, [blocks[i], blocks[(i + 2) % 12]])
                 for i in range(12)]
        instance = _Instance(specs, lab.sizes, set(), 80)
        picked = greedy_density(instance)
        covered, spent = set(), 0
        for i in picked:
            spent += instance.incremental(i, covered)
            covered.update(instance.sets[i])
        self.assertLessEqual(spent, 80)
        lab.close()

    def test_exact_truncation_falls_back_to_heuristic(self):
        from mirrorplan.solver import ExactLimit as Limit, solve
        lab = Lab()
        blocks = [lab.block(f'b{i}', 10) for i in range(20)]
        for digest in blocks:
            lab.put_primary(digest)
        specs = [lab.spec(f'O{i}', 10 + i, [blocks[i], blocks[(i + 1) % 20]])
                 for i in range(20)]
        outcome = solve(specs, lab.sizes, set(), set(), 80,
                        Limit(max_objects=24, max_nodes=10))
        self.assertEqual(outcome.mode, 'heuristic')
        self.assertTrue(outcome.truncated)
        self.assertFalse(outcome.proven_optimal)
        self.assertGreaterEqual(outcome.upper_bound, outcome.recovered_weight)
        self.assertLessEqual(outcome.write_bytes, 80)
        lab.close()


if __name__ == '__main__':
    unittest.main()
