"""镜像计划的执行：执行前重新核验依赖块、盘面指纹与剩余预算。

预览后盘面可能已经变化（巡检发现新坏块、其他运维写过镜像、空间被占用）。
执行阶段不相信预览快照，而是重新探测每一个块：

* 依据完全一致且预算仍充足：照计划复制；
* 盘面发生变化：默认基于当前盘面重新规划并执行（返回 replanned 结果与
  变更明细），``strict=True`` 时直接拒绝，要求值班员重新预览；
* 剩余预算不足：拒绝执行，不做部分写入。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import os

from .errors import BudgetExceededError, PlanStaleError
from .models import DiskLayout, PlanRequest, VALID
from .planner import MirrorPlan, build_plan, A_COPY, A_PRESENT


@dataclass
class ApplyResult:
    state: str                         # applied / replanned_applied / noop
    plan_id: str
    original_plan_id: str
    copied_blocks: list
    skipped_present: list
    write_bytes: int
    recovered_weight: int
    disk_free_after: int
    drift_changes: list = field(default_factory=list)
    replan: dict | None = None
    plan: MirrorPlan | None = None     # 实际执行所依据的计划（重规划后为新计划）

    def to_dict(self):
        payload = asdict(self)
        if self.plan is not None:
            payload['plan'] = self.plan.to_dict()
        return payload


def _rescan_basis(layout, plan):
    """按当前盘面重新探测计划涉及的每个块。"""
    current = []
    changes = []
    for row in plan.block_actions:
        from .models import probe_block
        primary_state, primary_size = probe_block(layout.primary, row['digest'])
        mirror_state, mirror_size = probe_block(layout.mirror, row['digest'])
        size = primary_size or mirror_size or row['size']
        current.append({'digest': row['digest'], 'size': size,
                        'primary': primary_state, 'mirror': mirror_state})
        if primary_state != row['primary'] or mirror_state != row['mirror']:
            changes.append({'digest': row['digest'],
                            'preview': {'primary': row['primary'], 'mirror': row['mirror']},
                            'current': {'primary': primary_state, 'mirror': mirror_state}})
    return current, changes


def _write_block(layout, digest):
    """以主盘可信字节原子替换镜像盘目标，返回写入字节数。"""
    from .models import block_path, probe_block
    source = block_path(layout.primary, digest)
    target = block_path(layout.mirror, digest)
    if probe_block(layout.mirror, digest)[0] == VALID:
        return 0, False
    with source.open('rb') as stream:
        data = stream.read()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name('.incoming-' + digest[:16])
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
        for directory in (target.parent, target.parent.parent):
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if tmp.exists():
            tmp.unlink()
    return len(data), True


def apply_plan(plan: MirrorPlan, layout: DiskLayout, *, strict=False):
    if str(layout.primary) != plan.layout['primary'] or str(layout.mirror) != plan.layout['mirror']:
        raise PlanStaleError('执行目录与计划预览时的盘面不一致')

    current_basis, changes = _rescan_basis(layout, plan)
    drifted = bool(changes)
    if drifted and strict:
        raise PlanStaleError('预览后盘面已变化，严格模式拒绝执行，请重新预览', changes)

    if drifted:
        # 重新提交一份等价请求，由规划器按当前盘面重新核验、重新求解。
        request = _request_from_plan(plan)
        fresh = build_plan(request, layout)
        result = _execute(fresh, layout, original=plan, changes=changes, replanned=True)
        result.replan = {
            'plan_id': fresh.plan_id,
            'recovered_weight': fresh.recovered_weight,
            'write_bytes': fresh.write_bytes,
            'selected': fresh.selected,
            'mode': fresh.mode,
            'proven_optimal': fresh.proven_optimal,
            'upper_bound': fresh.upper_bound,
            'note': fresh.note,
        }
        return result

    return _execute(plan, layout, original=plan, changes=[], replanned=False)


def _request_from_plan(plan):
    sizes = {row['digest']: row['size'] for row in plan.block_actions}
    specs = []
    from .models import ObjectSpec
    # 依据快照中的对象块清单：block_actions 只保留并集，需要从 object_reports
    # 无法还原单对象块序，因此计划序列化时额外保存 object_blocks。
    blocks_by_oid = plan.object_blocks
    for row in plan.object_reports:
        specs.append(ObjectSpec.create(row['oid'], row['weight'],
                                       blocks_by_oid[row['oid']], sizes))
    return PlanRequest.create(specs, plan.budget,
                              exact_limit=_exact_limit(plan),
                              large_threshold=60)


def _exact_limit(plan):
    # 计划未存阈值字段时用默认值；节点数信息保存在 nodes 字段仅供报告。
    return 24


def _execute(plan, layout, *, original, changes, replanned):
    free_now = layout.free_bytes()
    if plan.write_bytes > free_now:
        raise BudgetExceededError(
            f'镜像盘剩余 {free_now} 字节，少于计划实写 {plan.write_bytes} 字节，拒绝执行')
    # 预算本身也要复核：值班员给的可写限额不能被绕过。
    if plan.write_bytes > plan.budget:
        raise BudgetExceededError('计划实写超出本次可写预算')

    copied, skipped, total = [], [], 0
    for row in plan.block_actions:
        if row['action'] != A_COPY:
            if row['action'] == A_PRESENT:
                skipped.append(row['digest'])
            continue
        size, did_write = _write_block(layout, row['digest'])
        if did_write:
            copied.append(row['digest'])
            total += size
        else:
            skipped.append(row['digest'])

    # 写入后再次确认入选对象的每一个块在镜像盘上都可信，否则不算恢复成功。
    verified = _verify_recovery(plan, layout)
    # 状态以实际物理写入为准：所有块此前已就位时即使发生过重规划也是 noop。
    if not copied:
        state = 'noop'
    elif replanned:
        state = 'replanned_applied'
    else:
        state = 'applied'
    return ApplyResult(
        state=state,
        plan_id=plan.plan_id,
        original_plan_id=original.plan_id,
        copied_blocks=copied,
        skipped_present=skipped,
        write_bytes=total,
        recovered_weight=verified,
        disk_free_after=layout.free_bytes(),
        drift_changes=changes,
        plan=plan,
    )


def _verify_recovery(plan, layout):
    """恢复收益只承认镜像盘上块块可信的对象（主盘掉线视角）。"""
    from .models import probe_block
    blocks_by_oid = plan.object_blocks
    weight = 0
    for oid in plan.selected + plan.already_mirrored:
        ok = all(probe_block(layout.mirror, digest)[0] == VALID
                 for digest in blocks_by_oid[oid])
        if not ok:
            raise PlanStaleError(f'对象 {oid} 写入后仍无法完全从镜像恢复')
        weight += _weight_of(plan, oid)
    return weight


def _weight_of(plan, oid):
    for row in plan.object_reports:
        if row['oid'] == oid:
            return row['weight']
    raise KeyError(oid)
