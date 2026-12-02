"""主盘掉线视角的恢复核验：只允许读取镜像盘。

演练和值班复核共用这一入口。对象恢复要求其每个块都能在镜像盘上通过
摘要校验；任何一个块缺失、损坏或不可读，对象都不计入恢复收益。
"""
from __future__ import annotations

from .models import DiskLayout, VALID, probe_block


def verify_recovery(layout: DiskLayout, objects):
    """objects 为 ObjectSpec 序列。返回逐对象核验结果与汇总。"""
    results = []
    recovered_weight = 0
    for obj in objects:
        block_states = {}
        ok = True
        for digest in obj.blocks:
            state, size = probe_block(layout.mirror, digest)
            block_states[digest] = state
            if state != VALID:
                ok = False
        if ok:
            recovered_weight += obj.weight
        results.append({
            'oid': obj.oid,
            'weight': obj.weight,
            'recoverable_from_mirror': ok,
            'block_states': block_states,
            'missing_or_bad': [d for d, state in block_states.items() if state != VALID],
        })
    return {
        'objects': results,
        'recovered_count': sum(1 for row in results if row['recoverable_from_mirror']),
        'recovered_weight': recovered_weight,
        'total_weight': sum(obj.weight for obj in objects),
        'assumption': 'primary offline; only the single mirror volume is consulted',
    }
