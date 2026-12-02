"""性质测试：上界合法性与精确求解器正确性的随机对照（暴力枚举）。

运行：python3 -I tests/property_checks.py
"""
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mirrorplan.solver import (ExactLimit, _Instance, charge_upper_bound,
                               fractional_knapsack, greedy_density, solve_exact)


def brute_optimal(weights, sets, sizes, mirror, budget):
    n = len(weights)
    best = 0
    for mask in range(1 << n):
        union = set()
        weight = 0
        for i in range(n):
            if mask & (1 << i):
                union.update(sets[i])
                weight += weights[i]
        cost = sum(sizes[b] for b in union if b not in mirror)
        if cost <= budget:
            best = max(best, weight)
    return best


def main():
    rng = random.Random(20261202)
    for trial in range(400):
        n = rng.randint(1, 10)
        block_count = rng.randint(n, n + 6)
        sizes = {f'b{k}': rng.randint(5, 60) for k in range(block_count)}
        names = list(sizes)
        sets = []
        for _ in range(n):
            picked = rng.sample(names, rng.randint(1, min(3, block_count)))
            sets.append(frozenset(picked))
        weights = [rng.randint(1, 100) for _ in range(n)]
        mirror = frozenset(rng.sample(names, rng.randint(0, block_count // 2)))
        budget = rng.randint(0, sum(sizes.values()))

        class Obj:
            pass
        objects = []
        for i in range(n):
            obj = Obj()
            obj.oid = f'O{i}'
            obj.weight = weights[i]
            obj.blocks = tuple(sets[i])
            objects.append(obj)
        instance = _Instance(objects, sizes, mirror, budget)

        exact_set, _nodes, truncated = solve_exact(instance, ExactLimit())
        assert not truncated
        exact_weight = sum(instance.weights[i] for i in exact_set)
        truth = brute_optimal(weights, sets, sizes, mirror, budget)
        assert exact_weight == truth, (trial, exact_weight, truth)

        # 启发式不得超过最优；摊分上界不得低于最优。
        greedy = greedy_density(instance)
        greedy_weight = sum(instance.weights[i] for i in greedy)
        assert greedy_weight <= truth
        # 贪心方案本身必须可行：并集实写不超预算。
        covered = set(mirror)
        spent = 0
        for i in greedy:
            spent += instance.incremental(i, covered)
            covered.update(instance.sets[i])
        assert spent <= budget
        bound = charge_upper_bound(instance)
        assert bound >= truth, (trial, bound, truth)
        assert bound <= sum(weights)

        # 退化情形：没有任何共享块时，摊分价等于全价，分数背包就是经典上界。
        if all(len(sets[i] & sets[j]) == 0 for i in range(n) for j in range(i + 1, n)):
            full_items = [(weights[i], sum(sizes[b] for b in sets[i] if b not in mirror))
                          for i in range(n)]
            loose = fractional_knapsack(full_items, budget)
            assert math.ceil(loose - 1e-9) >= truth
    print('400 组随机实例：精确求解==暴力枚举，启发式<=最优<=摊分上界，全部成立')


if __name__ == '__main__':
    main()
