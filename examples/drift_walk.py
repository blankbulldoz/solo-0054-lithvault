"""共享块场景的完整演练：预览 → 破坏盘面 → 严格拒绝 → 默认重规划执行 → 单镜像核验。

每轮使用独立临时目录，不接触任何真实归档；脚本自身位于仓根，
以 `python3 -I examples/drift_walk.py` 运行。
"""
from __future__ import annotations

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mirrorplan.errors import PlanStaleError
from mirrorplan.executor import apply_plan
from mirrorplan.models import block_path
from mirrorplan.planner import build_plan
from mirrorplan.recovery import verify_recovery
from mirrorplan.scenario import (build_scenario_file, make_request,
                                 materialize, restore_permissions)

SCENARIO = Path(__file__).resolve().parent / 'scenarios' / 'shared_drift.json'


def main():
    data = build_scenario_file(SCENARIO)
    with TemporaryDirectory() as raw_workdir:
        workdir = Path(raw_workdir)
        layout, blocks = materialize(data, workdir)
        request = make_request(data, blocks)

        print('\n[1] 预览镜像计划')
        plan = build_plan(request, layout)
        (workdir / 'plan.json').write_text(plan.to_json(), encoding='utf-8')
        print(f"  入选 {plan.selected}，恢复权重 {plan.recovered_weight}，"
              f"实写 {plan.write_bytes}，proven={plan.proven_optimal}")
        assert plan.rejected and plan.rejected[0]['reason'] == 'primary_bad_block'

        # 预览后变化一：tier1 主盘块损坏（svc-1/svc-2 依赖它）。
        tier1 = next(digest for digest, row in blocks.items() if row['seed'] == 'tier1')
        target = block_path(layout.primary, tier1)
        target.write_bytes(b'CORRUPTED' + target.read_bytes()[9:])
        # 预览后变化二：x 块已被其他运维同步到镜像盘（免费块变多）。
        x = next(digest for digest, row in blocks.items() if row['seed'] == 'x')
        mirror_x = block_path(layout.mirror, x)
        mirror_x.parent.mkdir(parents=True, exist_ok=True)
        mirror_x.write_bytes(blocks[x]['_good'])

        print('\n[2] 严格模式执行：应拒绝过期计划')
        try:
            apply_plan(plan, layout, strict=True)
        except PlanStaleError as exc:
            print(f"  已拒绝: {exc}；变化 {len(exc.changes)} 处")
            assert len(exc.changes) == 2
        else:
            raise AssertionError('严格模式应当拒绝过期计划')

        print('\n[3] 默认模式执行：按当前盘面自动重规划并复制')
        result = apply_plan(plan, layout)
        print(f"  状态 {result.state}，漂移 {len(result.drift_changes)} 处，"
              f"复制 {len(result.copied_blocks)} 块，实写 {result.write_bytes}，"
              f"恢复权重 {result.recovered_weight}")
        assert result.state == 'replanned_applied'
        fresh = result.replan
        assert fresh is not None
        # tier1 损坏后 svc-1/svc-2 不可行，重规划结果不得再选它们。
        assert 'svc-1' not in fresh['selected'] and 'svc-2' not in fresh['selected']

        print('\n[4] 仅从单镜像盘核验恢复（主盘掉线视角）')
        report = verify_recovery(layout, request.objects)
        for row in report['objects']:
            print(f"  {row['oid']}: recoverable={row['recoverable_from_mirror']}")
        print(f"  汇总恢复权重 {report['recovered_weight']} / {report['total_weight']}")
        assert report['recovered_weight'] == result.recovered_weight

        print('\n[5] 用实际执行的计划再次执行：幂等，不应再写块')
        second = apply_plan(result.plan, layout)
        print(f"  二次执行状态 {second.state}，复制块 {len(second.copied_blocks)}")
        assert second.state == 'noop'
        assert second.copied_blocks == []

        restore_permissions(workdir)
    print('\n共享块漂移演练全部通过')


if __name__ == '__main__':
    main()
