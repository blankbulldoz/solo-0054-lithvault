"""恢复选择的求解器：小规模精确最优，大规模启发式加理论上界。

问题形式化：候选对象 i 权重 w_i，由若干去重块组成；镜像盘已有的块
零成本，其余块按块大小计费一次（多对象共享只写一次）。选出的对象集合
S 必须满足"并集实写字节 ≤ 预算"，且 S 中任何对象都不依赖主盘疑似坏块。
最大化 S 的权重和。这是带共享固定成本的背包变种，属 NP 难：

* 对象数不超过阈值时用分支限界 DFS 求精确最优，并明确标记 proven；
* 大批对象退回密度贪心，同时给出分数松弛上界，报告与上界的差距，
  绝不把启发式结果宣称为已证实最优。
"""
from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class ExactLimit:
    max_objects: int = 24
    max_nodes: int = 2_000_000


@dataclass
class SolveOutcome:
    mode: str                      # 'exact' 或 'heuristic'
    selected: tuple[str, ...]      # 按选择顺序排列的对象标识
    recovered_weight: int
    write_bytes: int               # 并集块实写字节（镜像已有块不计）
    write_blocks: tuple[str, ...]
    upper_bound: int               # 同预算下恢复总权重的理论上界
    proven_optimal: bool
    nodes: int = 0
    truncated: bool = False
    note: str = ''


class _Instance:
    """把候选对象预编译成求解器内部结构。"""

    def __init__(self, objects, sizes, mirror_blocks, budget):
        self.oids = [obj.oid for obj in objects]
        self.weights = [obj.weight for obj in objects]
        self.sets = [frozenset(obj.blocks) for obj in objects]
        self.sizes = sizes
        self.mirror = frozenset(mirror_blocks)
        self.budget = budget
        # 每个对象不考虑共享时的"全价"，用于排序与上界。
        self.full_cost = [sum(sizes[b] for b in blocks if b not in self.mirror)
                          for blocks in self.sets]

    def incremental(self, index, covered):
        return sum(self.sizes[b] for b in self.sets[index] if b not in covered)


def fractional_knapsack(items, budget):
    """分数背包上界：items 为 (weight, cost) 序列，cost 视为各自独立计费。

    当真实成本因共享而不超过这些逐项成本之和时，这里放松了约束，
    因此返回值是真实整数最优的合法上界（只会偏高）。
    """
    total = 0
    payable = []
    for weight, cost in items:
        if cost == 0:
            total += weight
        else:
            payable.append((weight, cost))
    payable.sort(key=lambda item: item[0] / item[1], reverse=True)
    rest = budget
    for weight, cost in payable:
        if rest <= 0:
            break
        if cost <= rest:
            total += weight
            rest -= cost
        else:
            total += weight * rest / cost
            rest = 0
            break
    return total


def charge_upper_bound(instance):
    """按块共享度摊分的分数背包上界（启发式模式的理论上限）。

    块 b 大小 s_b、被 k_b 个可行对象引用，则向每个引用对象摊 s_b/k_b。
    任意整数方案 S 的并集成本都不低于 sum_{i in S} 摊分价，因此分数背包
    在摊分价上的最优值 ≥ 真实整数最优，且所有摊分价之和恰为唯一块总字节。
    """
    refs = {}
    for blocks in instance.sets:
        for digest in blocks:
            if digest not in instance.mirror:
                refs[digest] = refs.get(digest, 0) + 1
    items = []
    for index, blocks in enumerate(instance.sets):
        price = sum(instance.sizes[b] / refs[b] for b in blocks if b not in instance.mirror)
        items.append((instance.weights[index], price))
    bound = fractional_knapsack(items, instance.budget)
    # 整数最优必为整数，对分数上界向上取整；再以可行对象总权重封顶。
    return min(math.ceil(bound - 1e-9), sum(instance.weights))


def greedy_density(instance):
    """密度贪心：每轮选 边际权重/边际实写成本 最大的对象。"""
    covered = set(instance.mirror)
    chosen = []
    remaining = set(range(len(instance.oids)))
    spent = 0
    while remaining:
        best = None
        for index in remaining:
            cost = instance.incremental(index, covered)
            if cost == 0:
                # 已被镜像或被先前选择完全覆盖：零成本必选，优先级最高。
                candidate = (float('inf'), instance.weights[index], 0, index)
            elif spent + cost <= instance.budget:
                candidate = (instance.weights[index] / cost, instance.weights[index], -cost, index)
            else:
                continue
            if best is None or candidate > best:
                best = candidate
        if best is None:
            break
        index = best[3]
        chosen.append(index)
        spent += instance.incremental(index, covered)
        covered.update(instance.sets[index])
        remaining.remove(index)
    return chosen


def greedy_by_weight(instance):
    """逐对象按权重降序放置（背包经典贪心），用于对照联合挑选。"""
    covered = set(instance.mirror)
    chosen = []
    spent = 0
    order = sorted(range(len(instance.oids)),
                   key=lambda i: (instance.weights[i], -instance.full_cost[i], instance.oids[i]),
                   reverse=True)
    for index in order:
        cost = instance.incremental(index, covered)
        if spent + cost <= instance.budget:
            chosen.append(index)
            spent += cost
            covered.update(instance.sets[index])
    return chosen


def solve_exact(instance, limit):
    """分支限界 DFS。返回 (选中下标集合, 访问节点数, 是否截断)。

    剪枝界是合法放松：每个非镜像块 b 按引用它的残差对象数 k_b 摊分价格
    s_b/k_b。任意残差整数方案 R 的并集实写成本都不低于 sum_{i in R} 摊分价，
    因此摊分价上的分数背包最优值不低于真实整数最优，只会偏高不会偏低。
    """
    order = sorted(range(len(instance.oids)),
                   key=lambda i: (instance.weights[i] / instance.full_cost[i]
                                  if instance.full_cost[i] else float('inf'),
                                  instance.weights[i]), reverse=True)
    n = len(order)
    # 先用密度贪心播种一个可行解，分支限界才有有效的剪枝基准。
    seed_indexes = greedy_density(instance)
    best_set = set(seed_indexes)
    best_weight = sum(instance.weights[i] for i in seed_indexes)
    nodes = 0

    def residual_bound(pos, covered, weight_now, budget_left):
        residual = order[pos:]
        refs = {}
        for idx in residual:
            for digest in instance.sets[idx]:
                if digest not in instance.mirror and digest not in covered:
                    refs[digest] = refs.get(digest, 0) + 1
        items = []
        for idx in residual:
            price = sum(instance.sizes[b] / refs[b]
                        for b in instance.sets[idx]
                        if b not in instance.mirror and b not in covered)
            items.append((instance.weights[idx], price))
        return weight_now + fractional_knapsack(items, budget_left)

    def dfs(pos, covered, spent, weight_now, picked):
        nonlocal best_set, best_weight, nodes
        nodes += 1
        if nodes > limit.max_nodes:
            return
        if weight_now > best_weight:
            best_weight, best_set = weight_now, set(picked)
        if pos == n:
            return
        # 摊分分数上界严格低于 incumbent 时该分支才不可能更优。
        if residual_bound(pos, covered, weight_now, instance.budget - spent) < best_weight:
            return
        idx = order[pos]
        cost = instance.incremental(idx, covered)
        # 包含分支（零边际成本对象包含严格不劣，直接只走包含）。
        if cost <= instance.budget - spent:
            added = [b for b in instance.sets[idx] if b not in covered]
            covered.update(added)
            picked.append(idx)
            dfs(pos + 1, covered, spent + cost, weight_now + instance.weights[idx], picked)
            picked.pop()
            for digest in added:
                covered.remove(digest)
        if cost > 0:
            dfs(pos + 1, covered, spent, weight_now, picked)

    dfs(0, set(instance.mirror), 0, 0, [])
    truncated = nodes > limit.max_nodes
    return best_set, min(nodes, limit.max_nodes + 1), truncated


def _finalize(instance, indexes, mode, **extra):
    selected = tuple(instance.oids[i] for i in indexes)
    covered = set(instance.mirror)
    write_blocks = []
    for i in indexes:
        for digest in instance.sets[i]:
            if digest not in covered:
                covered.add(digest)
                write_blocks.append(digest)
    write_bytes = sum(instance.sizes[b] for b in write_blocks)
    weight = sum(instance.weights[i] for i in indexes)
    return SolveOutcome(mode=mode, selected=selected, recovered_weight=weight,
                        write_bytes=write_bytes, write_blocks=tuple(write_blocks),
                        upper_bound=extra.pop('upper_bound', weight), **extra)


def solve(objects, sizes, mirror_blocks, bad_blocks, budget, limit=ExactLimit()):
    """入口：objects 已剔除依赖坏块的不可行对象。"""
    instance = _Instance(objects, sizes, mirror_blocks, budget)
    if not instance.oids:
        return SolveOutcome('exact', (), 0, 0, (), 0, True)
    if len(instance.oids) <= limit.max_objects:
        best_set, nodes, truncated = solve_exact(instance, limit)
        if not truncated:
            return _finalize(instance, sorted(best_set), 'exact',
                             upper_bound=sum(instance.weights[i] for i in best_set),
                             proven_optimal=True, nodes=nodes)
        # 极端情况下枚举截断：退回贪心，但保留已找到的较好者。
        greedy = greedy_density(instance)
        if sum(instance.weights[i] for i in best_set) > sum(instance.weights[i] for i in greedy):
            greedy = sorted(best_set)
        bound = charge_upper_bound(instance)
        outcome = _finalize(instance, greedy, 'heuristic', upper_bound=max(bound, sum(
            instance.weights[i] for i in greedy)), proven_optimal=False, nodes=nodes,
            truncated=True, note='精确枚举触达节点上限，结果为启发式方案')
        return outcome
    indexes = greedy_density(instance)
    bound = charge_upper_bound(instance)
    outcome = _finalize(instance, indexes, 'heuristic',
                        upper_bound=max(bound, sum(instance.weights[i] for i in indexes)),
                        proven_optimal=False)
    outcome.note = '候选对象超过精确求解阈值，使用密度贪心，上界为分数松弛估计'
    return outcome
