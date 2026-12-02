"""Command line for backup-to-vault take-over.

    python3 -m lithvault.migration plan      --fresh DIR --older DIR --budget N
    python3 -m lithvault.migration build     --fresh DIR --older DIR --dest NEW
    python3 -m lithvault.migration verify    --dest NEW
    python3 -m lithvault.migration accept    --dest NEW
    python3 -m lithvault.migration rollback  --older DIR --dest NEW
    python3 -m lithvault.migration inspect   --dest NEW

Every command prints one JSON document to stdout.  ``plan/build`` only read the
source backups; they never write to them.  ``build`` is repeatable: re-running
it against the same destination archives the previous attempt and builds again.
"""
import argparse
import json
import sys

from . import migrate
from .errors import VaultError


def _emit(value):
    json.dump(value, sys.stdout, ensure_ascii=False, indent=2, sort_keys=False)
    sys.stdout.write('\n')


def _parser():
    parser = argparse.ArgumentParser(prog='python3 -m lithvault.migration',
                                     description='从离线备份构建并接管砾仓容器')
    sub = parser.add_subparsers(dest='command', required=True)

    plan = sub.add_parser('plan', help='只读检查两份备份并给出接管计划')
    plan.add_argument('--fresh', required=True)
    plan.add_argument('--older')
    plan.add_argument('--point')
    plan.add_argument('--budget', type=int)
    plan.add_argument('--scope', choices=('checkpoint', 'all'), default='checkpoint')
    plan.add_argument('--baseline', choices=('auto', 'fresh', 'old'), default='auto')

    build = sub.add_parser('build', help='按计划构建新的容器目录')
    build.add_argument('--fresh', required=True)
    build.add_argument('--older')
    build.add_argument('--dest', required=True)
    build.add_argument('--point')
    build.add_argument('--budget', type=int)
    build.add_argument('--scope', choices=('checkpoint', 'all'), default='checkpoint')
    build.add_argument('--baseline', choices=('auto', 'fresh', 'old'), default='auto')
    build.add_argument('--replace', action='store_true')

    verify = sub.add_parser('verify', help='用新容器读取所有待接管检查点')
    verify.add_argument('--dest', required=True)

    accept = sub.add_parser('accept', help='验证通过后开放写入并记录保住/放弃的恢复点')
    accept.add_argument('--dest', required=True)

    rollback = sub.add_parser('rollback', help='退到旧备份并重新构建、验证、验收')
    rollback.add_argument('--older', required=True)
    rollback.add_argument('--dest', required=True)
    rollback.add_argument('--fresh')
    rollback.add_argument('--point')
    rollback.add_argument('--scope', choices=('checkpoint', 'all'), default='checkpoint')
    rollback.add_argument('--budget', type=int, default=0)
    rollback.add_argument('--keep', action='store_true',
                          help='保留现有目标目录，不归档上一次尝试')

    inspect = sub.add_parser('inspect', help='查看容器内的检查点、对象头与接管来源')
    inspect.add_argument('--dest', required=True)
    return parser


def main(argv=None):
    options = _parser().parse_args(argv)
    try:
        if options.command == 'plan':
            result = migrate.plan(options.fresh, options.older, point=options.point,
                                  budget=options.budget, scope=options.scope,
                                  baseline=options.baseline)
        elif options.command == 'build':
            result = migrate.build(options.fresh, options.older, options.dest,
                                   point=options.point, budget=options.budget,
                                   scope=options.scope, baseline=options.baseline,
                                   replace=options.replace)
        elif options.command == 'verify':
            result = migrate.verify(options.dest)
        elif options.command == 'accept':
            result = migrate.accept(options.dest)
        elif options.command == 'rollback':
            result = migrate.rollback(options.dest, options.older, point=options.point,
                                      scope=options.scope, fresh_root=options.fresh,
                                      budget=options.budget, replace=not options.keep)
        else:
            result = migrate.inspect_vault(options.dest)
    except VaultError as exc:
        _emit({'error': str(exc), 'status': exc.status})
        return 2
    _emit(result)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
