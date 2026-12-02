"""镜像计划的预览构造：核验盘面、分类对象、调用求解器、标注未入选原因。"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import hashlib
import json
import uuid

from .errors import PlanInputError
from .models import DiskLayout, PlanRequest, MISSING, CORRUPT, UNREADABLE
from .solver import ExactLimit, SolveOutcome, greedy_by_weight, solve

# 对象级原因码
R_MIRRORED = 'already_mirrored'          # 所有块本就在镜像盘，零成本保住
R_SELECTED = 'selected'                  # 入选本次计划
R_BAD_BLOCK = 'primary_bad_block'        # 依赖主盘疑似坏块，镜像又没有副本
R_NO_SOURCE = 'block_missing_everywhere'  # 块在主盘和镜像都不存在
R_BUDGET = 'budget_insufficient'         # 可行但本预算放不下

# 块级动作码
A_PRESENT = 'present'    # 镜像盘已有可信副本
A_COPY = 'copy'          # 需要从主盘复制
A_BLOCKED = 'blocked'    # 无可信来源
A_UNUSED = 'unused'      # 没有任何入选对象引用


def fingerprint(payload):
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


@dataclass
class ObjectReport:
    oid: str
    weight: int
    state: str
    reason: str
    detail: dict = field(default_factory=dict)


@dataclass
class MirrorPlan:
    plan_id: str
    created_at: str
    budget: int
    disk_free_at_preview: int
    recovered_weight: int
    write_bytes: int
    selected: list
    already_mirrored: list
    rejected: list
    not_chosen: list
    object_reports: list
    block_actions: list
    write_blocks: list
    mode: str
    proven_optimal: bool
    upper_bound: int
    bound_gap: int
    nodes: int
    truncated: bool
    note: str
    basis_fingerprint: str
    layout: dict
    object_blocks: dict

    def to_dict(self):
        return asdict(self)

    def to_json(self):
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, payload):
        return cls(**payload)


def _collect_sizes(objects):
    sizes = {}
    for obj in objects:
        for digest in obj.blocks:
            if digest in sizes and sizes[digest] != obj.sizes[digest]:
                raise PlanInputError(f'块 {digest[:12]}… 在不同对象中登记大小不一致')
            sizes[digest] = obj.sizes[digest]
    return sizes


def build_plan(request: PlanRequest, layout: DiskLayout):
    sizes = _collect_sizes(request.objects)
    # 一次核验所有涉及的块，规划与执行共用同一判定口径。
    views = {digest: layout.view(digest, size) for digest, size in sorted(sizes.items())}
    mirror_blocks = {digest for digest, view in views.items() if view.on_mirror}
    blocked = {}
    for digest, view in views.items():
        if view.on_mirror:
            continue
        if view.primary in (UNREADABLE, CORRUPT):
            blocked[digest] = R_BAD_BLOCK
        elif view.primary == MISSING:
            blocked[digest] = R_NO_SOURCE

    free_objects, feasible, rejected = [], [], []
    for obj in request.objects:
        bad = [b for b in obj.blocks if b in blocked]
        if bad:
            reason = blocked[bad[0]]
            rejected.append(ObjectReport(
                obj.oid, obj.weight, 'rejected', reason,
                {'blocked_blocks': bad,
                 'primary_states': {b: views[b].primary for b in bad}}))
            continue
        if all(b in mirror_blocks for b in obj.blocks):
            free_objects.append(obj)
        else:
            feasible.append(obj)

    limit = ExactLimit(request.exact_limit)
    outcome: SolveOutcome = solve(feasible, sizes, mirror_blocks, set(blocked),
                                  request.budget, limit)

    chosen = set(outcome.selected)
    selected_set = set(outcome.selected)
    covered = set(mirror_blocks) | set(outcome.write_blocks)
    not_chosen = []
    for obj in feasible:
        if obj.oid in chosen:
            continue
        full_cost = sum(sizes[b] for b in obj.blocks if b not in mirror_blocks)
        marginal = sum(sizes[b] for b in obj.blocks if b not in covered)
        affordable = full_cost <= request.budget
        not_chosen.append(ObjectReport(
            obj.oid, obj.weight, 'not_chosen', R_BUDGET,
            {'full_write_cost': full_cost,
             'marginal_cost_under_plan': marginal,
             'budget_remaining': request.budget - outcome.write_bytes,
             'fits_budget_alone': affordable}))

    weight_by_oid = {obj.oid: obj.weight for obj in feasible}
    object_reports = (
        [asdict(ObjectReport(obj.oid, obj.weight, 'already_mirrored', R_MIRRORED,
                             {'write_cost': 0})) for obj in free_objects]
        + [asdict(ObjectReport(oid, weight_by_oid[oid], 'selected', R_SELECTED, {}))
           for oid in outcome.selected]
        + [asdict(row) for row in rejected]
        + [asdict(row) for row in not_chosen]
    )

    referenced = set(sizes)
    write_set = set(outcome.write_blocks)
    block_actions = []
    for digest in sorted(referenced):
        view = views[digest]
        if digest in write_set:
            action = A_COPY
        elif digest in blocked:
            action = A_BLOCKED
        elif view.on_mirror:
            action = A_PRESENT
        else:
            action = A_UNUSED
        block_actions.append({
            'digest': digest, 'size': view.size,
            'primary': view.primary, 'mirror': view.mirror, 'action': action,
        })

    free_weight = sum(obj.weight for obj in free_objects)
    total_upper = free_weight + outcome.upper_bound
    recovered = free_weight + outcome.recovered_weight
    mode_note = outcome.note
    if outcome.proven_optimal:
        mode_note = '候选规模在精确枚举阈值内，已用分支限界枚举证实为同预算最优'
    else:
        mode_note = (mode_note or '启发式方案') + (
            f'；理论上界与当前方案相差 {total_upper - recovered} 权重，'
            '当前方案不能视为已证实最优')

    basis = {
        'budget': request.budget,
        'objects': [{'oid': o.oid, 'weight': o.weight, 'blocks': list(o.blocks)}
                    for o in request.objects],
        'blocks': [{'digest': d, 'size': views[d].size,
                    'primary': views[d].primary, 'mirror': views[d].mirror}
                   for d in sorted(sizes)],
    }
    plan = MirrorPlan(
        plan_id=uuid.uuid4().hex,
        created_at=datetime.now(timezone.utc).isoformat(),
        budget=request.budget,
        disk_free_at_preview=layout.free_bytes(),
        recovered_weight=recovered,
        write_bytes=outcome.write_bytes,
        selected=list(outcome.selected),
        already_mirrored=[obj.oid for obj in free_objects],
        rejected=[asdict(row) for row in rejected],
        not_chosen=[asdict(row) for row in not_chosen],
        object_reports=object_reports,
        block_actions=block_actions,
        write_blocks=list(outcome.write_blocks),
        mode=outcome.mode,
        proven_optimal=outcome.proven_optimal,
        upper_bound=total_upper,
        bound_gap=total_upper - recovered,
        nodes=outcome.nodes,
        truncated=outcome.truncated,
        note=mode_note,
        basis_fingerprint=fingerprint(basis),
        layout={'primary': str(layout.primary), 'mirror': str(layout.mirror)},
        object_blocks={obj.oid: list(obj.blocks) for obj in request.objects},
    )
    return plan


def weight_order_comparison(request: PlanRequest, layout: DiskLayout):
    """供演练核对：同一盘面与预算下，密度/联合挑选与逐权重放置的差异。"""
    sizes = _collect_sizes(request.objects)
    views = {digest: layout.view(digest, size) for digest, size in sorted(sizes.items())}
    mirror_blocks = {digest for digest, view in views.items() if view.on_mirror}
    blocked = {d for d, v in views.items()
               if not v.on_mirror and v.primary in (UNREADABLE, CORRUPT, MISSING)}
    usable = tuple(obj for obj in request.objects
                   if not any(b in blocked for b in obj.blocks))
    from .solver import _Instance
    instance = _Instance(usable, sizes, mirror_blocks, request.budget)
    weight_picked = greedy_by_weight(instance)
    joint = solve(usable, sizes, mirror_blocks, blocked, request.budget,
                  ExactLimit(request.exact_limit))
    return {
        'weight_order': {
            'objects': [instance.oids[i] for i in weight_picked],
            'recovered_weight': sum(instance.weights[i] for i in weight_picked),
            'write_bytes': _write_bytes(instance, weight_picked),
        },
        'joint': {
            'mode': joint.mode,
            'proven_optimal': joint.proven_optimal,
            'objects': list(joint.selected),
            'recovered_weight': joint.recovered_weight,
            'write_bytes': joint.write_bytes,
            'upper_bound': joint.upper_bound,
        },
    }


def _write_bytes(instance, indexes):
    covered = set(instance.mirror)
    total = 0
    for i in indexes:
        for digest in instance.sets[i]:
            if digest not in covered:
                covered.add(digest)
                total += instance.sizes[digest]
    return total
