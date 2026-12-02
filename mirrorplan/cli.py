"""镜像计划命令行入口：preview / apply / verify / compare。

用法：
  python -m mirrorplan preview --scenario examples/scenarios/small.json --workdir /tmp/drv
  python -m mirrorplan apply    --plan /tmp/drv/plan.json --workdir /tmp/drv
  python -m mirrorplan verify   --scenario examples/scenarios/small.json --workdir /tmp/drv
  python -m mirrorplan compare  --scenario examples/scenarios/small.json --workdir /tmp/drv

所有物理盘面都在 --workdir 下按 primary/、mirror/ 隔离生成，不接触真实归档。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .errors import MirrorPlanError, PlanStaleError
from .planner import build_plan, weight_order_comparison
from .executor import apply_plan
from .recovery import verify_recovery
from .scenario import (build_scenario_file, make_request, materialize,
                       request_from_file, restore_permissions)


def _load(scenario_path, workdir):
    data = build_scenario_file(scenario_path)
    layout, blocks = materialize(data, workdir)
    request = make_request(data, blocks)
    return data, layout, request, blocks


def _print_plan(plan):
    line = '=' * 72
    print(line)
    print(f"镜像计划 {plan.plan_id}  生成于 {plan.created_at}")
    print(line)
    print(f"本次可写预算        : {plan.budget} 字节")
    print(f"预览时镜像盘剩余    : {plan.disk_free_at_preview} 字节")
    print(f"计划实写（去重后）  : {plan.write_bytes} 字节，共 {len(plan.write_blocks)} 个块")
    print(f"恢复总权重          : {plan.recovered_weight}")
    print(f"求解模式            : {plan.mode}，proven_optimal={plan.proven_optimal}")
    if plan.proven_optimal:
        print(f"理论上界            : {plan.upper_bound}（已证实最优，差距 0）")
    else:
        print(f"理论上界            : {plan.upper_bound}，当前最多还可能多保住 "
              f"{plan.bound_gap} 权重（上界，非已证实可达）")
    print(f"说明                : {plan.note}")
    print('-' * 72)
    print(f"入选对象 {len(plan.selected)} 个: {', '.join(plan.selected) or '（无）'}")
    if plan.already_mirrored:
        print(f"零成本已在镜像 {len(plan.already_mirrored)} 个: {', '.join(plan.already_mirrored)}")
    if plan.rejected:
        print(f"不可行对象 {len(plan.rejected)} 个:")
        for row in plan.rejected:
            bad = ','.join(d[:12] + '…' for d in row['detail']['blocked_blocks'])
            reason = {'primary_bad_block': '主盘疑似坏块且镜像无副本',
                      'block_missing_everywhere': '主盘镜像均无此块'}.get(row['reason'], row['reason'])
            print(f"  - {row['oid']}（权重 {row['weight']}）: {reason}；块 {bad}")
    if plan.not_chosen:
        print(f"可行但未入选 {len(plan.not_chosen)} 个:")
        for row in plan.not_chosen:
            detail = row['detail']
            print(f"  - {row['oid']}（权重 {row['weight']}）: 预算不足；"
                  f"独立实写 {detail['full_write_cost']}，计划内边际 "
                  f"{detail['marginal_cost_under_plan']}，预算剩余 "
                  f"{detail['budget_remaining']}")
    print('-' * 72)
    counts = {}
    for row in plan.block_actions:
        counts[row['action']] = counts.get(row['action'], 0) + 1
    print('块动作汇总: ' + ', '.join(f"{key}={value}" for key, value in sorted(counts.items())))
    print(line)


def cmd_preview(args):
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    data, layout, request, _blocks = _load(args.scenario, workdir)
    plan = build_plan(request, layout)
    out = _plan_path(args, workdir)
    out.write_text(plan.to_json(), encoding='utf-8')
    _print_plan(plan)
    print(f"计划已保存: {out}")


def _plan_path(args, workdir):
    if args.plan:
        return Path(args.plan)
    return workdir / 'plan.json'


def cmd_apply(args):
    workdir = Path(args.workdir)
    payload = json.loads(Path(args.plan).read_text(encoding='utf-8'))
    from .planner import MirrorPlan
    plan = MirrorPlan.from_dict(payload)
    from .models import DiskLayout
    layout = DiskLayout.at(workdir / 'primary', workdir / 'mirror')
    try:
        result = apply_plan(plan, layout, strict=args.strict)
    except PlanStaleError as exc:
        print(f"计划已过期: {exc}")
        for change in exc.changes:
            print(f"  块 {change['digest'][:12]}…: 预览 {change['preview']} → 当前 {change['current']}")
        return 2
    body = result.to_dict()
    out = workdir / 'apply-result.json'
    out.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"执行状态: {result.state}")
    if result.drift_changes:
        print(f"检测到盘面变化 {len(result.drift_changes)} 处，已按当前盘面重新规划:")
        for change in result.drift_changes:
            print(f"  块 {change['digest'][:12]}…: {change['preview']} → {change['current']}")
        if result.replan:
            print(f"  新方案: 权重 {result.replan['recovered_weight']}，"
                  f"实写 {result.replan['write_bytes']}，入选 {result.replan['selected']}")
    print(f"复制块 {len(result.copied_blocks)} 个，实写 {result.write_bytes} 字节")
    print(f"核验恢复权重: {result.recovered_weight}；镜像盘剩余 {result.disk_free_after} 字节")
    print(f"执行结果已保存: {out}")
    return 0


def cmd_verify(args):
    workdir = Path(args.workdir)
    layout = _layout_from(workdir)
    if args.plan:
        payload = json.loads(Path(args.plan).read_text(encoding='utf-8'))
        from .models import ObjectSpec
        sizes = {row['digest']: row['size'] for row in payload['block_actions']}
        specs = [ObjectSpec.create(oid, _weight(payload, oid), blocks, sizes)
                 for oid, blocks in payload['object_blocks'].items()]
        result = verify_recovery(layout, specs)
    else:
        if not args.scenario:
            print('错误: verify 需要 --scenario 或 --plan', file=sys.stderr)
            return 4
        # 只复用当前盘面做核验，绝不重新铺盘覆盖执行结果。
        request = request_from_file(args.scenario)
        result = verify_recovery(layout, request.objects)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['recovered_weight'] > 0 or result['total_weight'] == 0 else 1


def _layout_from(workdir):
    from .models import DiskLayout
    workdir = Path(workdir)
    return DiskLayout.at(workdir / 'primary', workdir / 'mirror')


def _weight(payload, oid):
    for row in payload['object_reports']:
        if row['oid'] == oid:
            return row['weight']
    raise KeyError(oid)


def cmd_compare(args):
    workdir = Path(args.workdir)
    data, layout, request, _blocks = _load(args.scenario, workdir) \
        if not _has_disk(workdir) else \
        (build_scenario_file(args.scenario), _layout_from(workdir),
         request_from_file(args.scenario), None)
    comparison = weight_order_comparison(request, layout)
    print(json.dumps(comparison, ensure_ascii=False, indent=2))
    a = comparison['weight_order']['recovered_weight']
    b = comparison['joint']['recovered_weight']
    print(f"\n逐权重放置恢复 {a} 权重；联合挑选恢复 {b} 权重；差异 {b - a}")
    return 0 if a != b else 3


def _has_disk(workdir):
    workdir = Path(workdir)
    return (workdir / 'primary').is_dir() and (workdir / 'mirror').is_dir() and (
        list((workdir / 'primary').glob('*/*')) or list((workdir / 'mirror').glob('*/*')))


def main(argv=None):
    parser = argparse.ArgumentParser(description='镜像盘应急复制计划工具')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('preview', help='预览镜像计划')
    p.add_argument('--scenario', required=True)
    p.add_argument('--workdir', required=True)
    p.add_argument('--plan')
    p.set_defaults(func=cmd_preview)

    p = sub.add_parser('apply', help='重新核验后执行计划')
    p.add_argument('--plan', required=True)
    p.add_argument('--workdir', required=True)
    p.add_argument('--strict', action='store_true', help='盘面变化时直接拒绝而非重规划')
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser('verify', help='仅从镜像盘核验恢复结果')
    p.add_argument('--scenario')
    p.add_argument('--plan')
    p.add_argument('--workdir', required=True)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser('compare', help='对照逐权重放置与联合挑选')
    p.add_argument('--scenario', required=True)
    p.add_argument('--workdir', required=True)
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser('cleanup', help='恢复演练坏块权限以便清理临时目录')
    p.add_argument('--workdir', required=True)
    p.set_defaults(func=cmd_cleanup)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except MirrorPlanError as exc:
        print(f'错误: {exc}', file=sys.stderr)
        return 4


def cmd_cleanup(args):
    """恢复演练目录中不可读块的权限，便于删除临时盘。"""
    restore_permissions(args.workdir)
    print(f'已恢复 {args.workdir} 下的读取权限')


if __name__ == '__main__':
    raise SystemExit(main())
