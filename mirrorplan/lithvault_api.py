"""砾仓 HTTP 层与镜像计划引擎之间的适配。

值班员通过 /api/mirror-plans 提交对象权重与本次可写字节数：

  POST /api/mirror-plans
    {"budget": 12000, "exact_limit": 24,
     "objects": [{"version": 12, "weight": 80}, ...]}

对象的块清单从元数据目录的 version_blocks/blocks 表读取，盘面状态由
Volumes 实测；计划预览与执行都走 physical 会话，与回收串行，避免查询后
块被收走。执行入口先重新核验，盘面漂移时默认重规划，strict 时返回 409。
"""
from __future__ import annotations

from lithvault.errors import VaultError
from .planner import build_plan
from .executor import apply_plan as engine_apply
from .models import DiskLayout, ObjectSpec, PlanRequest
from .errors import PlanStaleError, BudgetExceededError, PlanInputError

# 计划只保存在进程内：预览与执行通常相邻发生，重启后要求重新预览。
_PLAN_STORE = {}


def _volumes_layout(volumes):
    return DiskLayout(volumes.roots['primary'], volumes.roots['mirror'])


def _load_object(db, version):
    row = db.execute('SELECT id,key,deleted FROM versions WHERE id=?', (version,)).fetchone()
    if not row:
        raise VaultError(f'版本 {version} 不存在', 404)
    if row['deleted']:
        raise VaultError(f'版本 {version} 是删除标记，不能纳入恢复计划')
    blocks = db.execute('SELECT b.digest,b.size FROM version_blocks r '
                        'JOIN blocks b USING(digest) WHERE r.version=? ORDER BY r.ordinal',
                        (version,)).fetchall()
    if not blocks:
        raise VaultError(f'版本 {version} 没有任何块')
    return row['key'], [block['digest'] for block in blocks], \
        {block['digest']: block['size'] for block in blocks}


def preview(db, volumes, payload):
    budget = _integer(payload, 'budget', minimum=0)
    exact_limit = _integer(payload, 'exact_limit', default=24, minimum=1, maximum=64)
    rows = payload.get('objects')
    if not isinstance(rows, list) or not rows:
        raise VaultError('objects 必须是非空数组')
    specs, sizes, keys = [], {}, {}
    for row in rows:
        if not isinstance(row, dict) or 'version' not in row or 'weight' not in row:
            raise VaultError('每个对象需要 version 与 weight')
        version = _integer(row, 'version', minimum=1)
        weight = _integer(row, 'weight', minimum=1)
        key, digests, block_sizes = _load_object(db, version)
        sizes.update(block_sizes)
        oid = str(version)
        keys[oid] = key
        specs.append(ObjectSpec.create(oid, weight, digests, sizes))
    try:
        request = PlanRequest.create(specs, budget, exact_limit=exact_limit)
        plan = build_plan(request, _volumes_layout(volumes))
    except PlanInputError as exc:
        raise VaultError(str(exc))
    body = plan.to_dict()
    body['object_keys'] = keys
    _PLAN_STORE[plan.plan_id] = plan
    return body, 201


def apply(db, volumes, plan_id, strict):
    plan = _PLAN_STORE.get(plan_id)
    if plan is None:
        raise VaultError('镜像计划不存在或已过期，请重新预览', 404)
    try:
        result = engine_apply(plan, _volumes_layout(volumes), strict=strict)
    except PlanStaleError as exc:
        raise VaultError(f'{exc}；变化 {len(exc.changes)} 处', 409) from exc
    except BudgetExceededError as exc:
        raise VaultError(str(exc), 409) from exc
    if result.replan is not None:
        _PLAN_STORE[result.plan_id] = result.plan
    return result.to_dict(), 200


def _integer(payload, name, *, minimum=None, maximum=None, default=None):
    value = payload.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise VaultError(f'参数 {name} 必须是整数')
    if minimum is not None and value < minimum:
        raise VaultError(f'参数 {name} 不能小于 {minimum}')
    if maximum is not None and value > maximum:
        raise VaultError(f'参数 {name} 不能大于 {maximum}')
    return value
