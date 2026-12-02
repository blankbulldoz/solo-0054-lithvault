"""块目录布局迁移：摘要前两位目录（旧）<-> 前四位目录（新）。

硬性约束与实现策略
------------------
1. 逐盘（primary / mirror）独立推进，进度持久化在元数据目录的
   ``layout_*`` 表中；主盘与镜像盘可以停在不同阶段。
2. 每个 ``(盘位, 摘要)`` 的调和以盘面真实文件为唯一依据：先分别校验新旧
   两个位置的字节，再用同一盘内的原子 ``rename/os.replace`` 归位。迁移
   过程不做整盘拷贝，正常步骤不新增物理字节，因此天然满足“空闲空间只够
   临时多放两个最大块”。
3. 只有当目标布局路径上的文件通过 SHA-256 校验后，才清理另一位置的副本；
   两个位置都没有可信字节时保留现场并记为 unresolved，绝不删除可能仍受
   引用的唯一可信副本（可信副本可能在另一块盘上，读取层会跨盘回退）。
4. 每个条目先完成物理操作、再提交逐条日志；任何时刻掉电（包括
   ``os._exit`` 模拟）后，新进程用 ``resume`` 重新扫描即可幂等继续；
   ``start --direction down`` 或 HTTP ``/api/migration/rollback`` 可原地
   切回旧布局，回滚同样可中断、可续跑。
"""
from contextlib import contextmanager
from dataclasses import dataclass
import argparse
import fcntl
import json
import os
import sys
import threading
import time

from .config import BLOCK_LIMIT
from .errors import Conflict, VaultError
from .volumes import LEGACY_PREFIX_LEN, NEW_PREFIX_LEN, _fsync_directory

ROLES = ('primary', 'mirror')

#: 同进程内防止两个 HTTP 请求同时跑迁移；跨进程由 .migration.lock 的 flock 兜底。
_RUN_LOCK = threading.Lock()


# ---------------------------------------------------------------- 写入策略

def write_prefix(db, role):
    """新写入（上传暂存、补镜像、修复）应使用的摘要前缀长度。

    战役方向即该盘当前的目标布局：升级中/升级后写前四位；切回中/切回后
    写前两位；从未迁移的仓保持旧布局，与历史行为完全一致。
    """
    row = db.execute('SELECT direction FROM layout_migration WHERE role=?', (role,)).fetchone()
    if row is None:
        return LEGACY_PREFIX_LEN
    return NEW_PREFIX_LEN if row['direction'] == 'up' else LEGACY_PREFIX_LEN


# ---------------------------------------------------------------- 空间守卫

class SpaceGuard:
    """把每盘峰值物理占用约束在 ``基线 + slack_blocks * 最大块`` 之内。

    演练环境把每盘剩余空间建模为“恰好够临时放两个最大块”，故
    ``slack_blocks=2``。迁移归位本身只做改名；守卫主要约束并发写入
    （Volumes.put 的临时文件 + 原子替换）。
    """

    def __init__(self, volumes, largest_block, slack_blocks=2, *, baseline=None):
        self.volumes = volumes
        self.largest_block = max(1, int(largest_block or BLOCK_LIMIT))
        self.slack_blocks = int(slack_blocks)
        self.slack_bytes = self.largest_block * self.slack_blocks
        self.baseline = dict(baseline) if baseline else {r: volumes.disk_used(r) for r in volumes.roots}
        self.ceiling = {r: self.baseline[r] + self.slack_bytes for r in self.baseline}
        self.peak = dict(self.baseline)

    def observe(self, role):
        used = self.volumes.disk_used(role)
        self.peak[role] = max(self.peak.get(role, used), used)
        return used

    def before_write(self, role, nbytes):
        used = self.volumes.disk_used(role)
        projected = used + max(0, int(nbytes or 0))
        self.peak[role] = max(self.peak.get(role, used), projected)
        ceiling = self.ceiling.get(role, used + self.slack_bytes)
        if projected > ceiling:
            raise VaultError(
                f'盘位 {role} 空间上限：当前 {used} B，写入 {nbytes} B 后峰值 '
                f'{projected} B 超过基线 {self.baseline.get(role)} B 加 '
                f'{self.slack_blocks} 个最大块（{self.largest_block} B/块，'
                f'余量 {self.slack_bytes} B）的上限 {ceiling} B', 507)


def largest_block_size(db=None, volumes=None):
    if db is not None:
        row = db.execute('SELECT COALESCE(MAX(size), 0) AS m FROM blocks').fetchone()
        if row and row['m']:
            return int(row['m'])
    if volumes is not None:
        sizes = [item.size for item in volumes.inventory_files()]
        if sizes:
            return max(sizes)
    return BLOCK_LIMIT


# ---------------------------------------------------------------- 进程锁

class MigrationLock:
    """跨进程互斥锁；进程被 SIGKILL/os._exit 时内核自动释放 flock。"""

    def __init__(self, catalog):
        self.path = catalog.path.parent / '.migration.lock'
        self._fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self._fd)
            self._fd = None
            raise Conflict('已有迁移进程在运行（或锁未释放），请先查询 /api/migration 状态') from exc
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
            self._fd = None


@contextmanager
def run_lock(catalog):
    if not _RUN_LOCK.acquire(blocking=False):
        raise Conflict('本进程已有迁移任务在执行')
    try:
        with MigrationLock(catalog):
            yield
    finally:
        _RUN_LOCK.release()


# ---------------------------------------------------------------- 单条目调和

@dataclass(frozen=True)
class ItemResult:
    role: str
    digest: str
    direction: str
    status: str        # done | unresolved
    action: str
    detail: str
    size: int


def reconcile_item(volumes, role, digest, direction):
    """把一个 ``(盘位, 摘要)`` 调和到战役目标布局。纯盘面操作，幂等。"""
    target_len = NEW_PREFIX_LEN if direction == 'up' else LEGACY_PREFIX_LEN
    source_len = LEGACY_PREFIX_LEN if direction == 'up' else NEW_PREFIX_LEN
    target = volumes.path_for(role, digest, target_len)
    source = volumes.path_for(role, digest, source_len)
    target_probe = volumes.probe_path(target, digest)
    source_probe = volumes.probe_path(source, digest)
    target_label = '前四位' if direction == 'up' else '前两位'
    source_label = '前两位' if direction == 'up' else '前四位'

    try:
        # 情形一：目标位置已有校验通过的字节 —— 它就是受引用的可信副本，
        # 另一位置无论好坏都是冗余/诱饵，确认目标后再清理。
        if target_probe.state == 'valid':
            if source.exists() and source.is_file():
                os.unlink(source)
                _fsync_directory(source.parent)
                if source_probe.state == 'valid':
                    action = 'removed_duplicate'
                    detail = f'{target_label}目标已有可信副本（{target_probe.size} B），删除{source_label}的重复文件'
                else:
                    action = 'removed_defective_copy'
                    detail = (f'{target_label}目标已有可信副本（{target_probe.size} B），'
                              f'清理{source_label}位置状态为 {source_probe.state} 的坏副本/诱饵')
            else:
                action = 'target_in_place'
                detail = f'{target_label}目标位置已是校验通过的副本（{target_probe.size} B）'
            return ItemResult(role, digest, direction, 'done', action, detail, target_probe.size)

        # 情形二：目标不可信而源位置可信 —— 原子改名归位；若目标是损坏文件，
        # os.replace 直接原子覆盖，全程不产生第二份完整字节。
        if source_probe.state == 'valid':
            target.parent.mkdir(parents=True, exist_ok=True)
            replaced = target.exists()
            os.replace(source, target)
            _fsync_directory(target.parent)
            _fsync_directory(source.parent)
            check = volumes.probe_path(target, digest)
            if check.state != 'valid':
                return ItemResult(role, digest, direction, 'unresolved', 'move_verify_failed',
                                  f'改名后目标校验状态为 {check.state}，未清理任何路径', source_probe.size)
            action = 'replaced_defective_target' if replaced else 'moved_into_target'
            detail = (f'{source_label}源位置为可信字节（{source_probe.size} B），原子移动到'
                      f'{target_label}目标' + ('，并覆盖损坏的目标文件' if replaced else ''))
            return ItemResult(role, digest, direction, 'done', action, detail, source_probe.size)

        # 情形三：该盘两个位置都没有可信字节 —— 保留全部现场，交由跨盘回退/
        # 补镜像/修复处理，下一轮 resume 再调和。
        return ItemResult(role, digest, direction, 'unresolved', 'no_trusted_copy',
                          f'该盘{target_label}位置={target_probe.state}、{source_label}位置='
                          f'{source_probe.state}；无可信字节，保留现场等待修复',
                          target_probe.size or source_probe.size or 0)
    except OSError as exc:
        return ItemResult(role, digest, direction, 'unresolved', 'io_error',
                          f'{type(exc).__name__}: {exc}', target_probe.size or source_probe.size or 0)


# ---------------------------------------------------------------- 持久日志

def _now():
    return time.time()


def _begin_campaign(catalog, direction):
    ts = _now()
    with catalog.session(write=True) as db:
        db.execute(
            'INSERT INTO layout_campaign(id,direction,status,started_at,updated_at,completed_at) '
            "VALUES(1,?,'running',?,?,NULL) ON CONFLICT(id) DO UPDATE SET "
            'direction=excluded.direction,status=excluded.status,'
            'started_at=excluded.started_at,updated_at=excluded.updated_at,completed_at=NULL',
            (direction, ts, ts))
        db.execute('DELETE FROM layout_migration_items WHERE direction=?', (direction,))
        db.execute('DELETE FROM layout_migration_events WHERE direction=?', (direction,))
        for role in ROLES:
            db.execute(
                'INSERT INTO layout_migration(role,direction,phase,total,processed,unresolved,'
                'peak_extra_bytes,started_at,updated_at,completed_at) '
                "VALUES(?,?, 'pending',0,0,0,0,?,?,NULL) ON CONFLICT(role) DO UPDATE SET "
                'direction=excluded.direction,phase=excluded.phase,total=0,processed=0,'
                'unresolved=0,peak_extra_bytes=0,last_digest=NULL,last_action=NULL,'
                'started_at=excluded.started_at,updated_at=excluded.updated_at,completed_at=NULL',
                (role, direction, ts, ts))


def _journal_item(catalog, direction, result, seq):
    ts = _now()
    with catalog.session(write=True) as db:
        db.execute(
            'INSERT INTO layout_migration_items(role,digest,direction,status,action,detail,size,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(role,digest,direction) DO UPDATE SET '
            'status=excluded.status,action=excluded.action,detail=excluded.detail,'
            'size=excluded.size,updated_at=excluded.updated_at',
            (result.role, result.digest, direction, result.status, result.action,
             result.detail, result.size, ts))
        db.execute(
            'UPDATE layout_migration SET processed=(SELECT COUNT(*) FROM layout_migration_items '
            'WHERE role=? AND direction=? AND status=\'done\'), '
            'unresolved=(SELECT COUNT(*) FROM layout_migration_items '
            'WHERE role=? AND direction=? AND status=\'unresolved\'), '
            'last_digest=?,last_action=?,updated_at=? WHERE role=?',
            (result.role, direction, result.role, direction,
             result.digest, result.action, ts, result.role))
        db.execute('UPDATE layout_campaign SET updated_at=? WHERE id=1', (ts,))
        db.execute(
            'INSERT INTO layout_migration_events(at,role,direction,seq,kind,digest,message) '
            'VALUES(?,?,?,?,?,?,?)',
            (ts, result.role, direction, seq, result.status, result.digest,
             f'{result.action}: {result.detail}'))


def _campaign_row(catalog):
    with catalog.session() as db:
        return db.execute('SELECT * FROM layout_campaign WHERE id=1').fetchone()


# ---------------------------------------------------------------- 战役执行

def _run_loop(catalog, volumes, direction, *, crash_after=None, step_delay=0.0, progress=None):
    # 本轮战役私有的峰值计量守卫（基线为战役开始时的盘面）；不挂到
    # volumes.guard 上，以免给长驻服务进程之后的普通写入留下过期配额。
    with catalog.session() as db:
        largest = largest_block_size(db, volumes)
    guard = SpaceGuard(volumes, largest)

    seq = 0
    for role in ROLES:
        ts = _now()
        with catalog.session(write=True) as db:
            db.execute(
                "INSERT INTO layout_migration(role,direction,phase,updated_at) VALUES(?,?, 'running',?) "
                'ON CONFLICT(role) DO UPDATE SET direction=excluded.direction,phase=\'running\','
                'updated_at=excluded.updated_at,completed_at=NULL',
                (role, direction, ts))
        files = volumes.scan(role)
        digests = sorted({item.digest for item in files})
        with catalog.session(write=True) as db:
            db.execute('UPDATE layout_migration SET total=? WHERE role=?', (len(digests), role))

        for digest in digests:
            result = reconcile_item(volumes, role, digest, direction)
            seq += 1
            _journal_item(catalog, direction, result, seq)
            guard.observe(role)
            if progress is not None:
                progress(result, seq, len(digests))
            if step_delay:
                time.sleep(max(0.0, float(step_delay)))
            if crash_after is not None and seq >= int(crash_after):
                # 模拟掉电：日志已逐条目提交，此处立即终止且不做任何清理。
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(137)

        volumes.prune_empty_dirs(role)
        peak_extra = max(0, guard.peak.get(role, 0) - guard.baseline.get(role, 0))
        with catalog.session(write=True) as db:
            db.execute(
                "UPDATE layout_migration SET phase='done', "
                'processed=(SELECT COUNT(*) FROM layout_migration_items '
                "WHERE role=? AND direction=? AND status='done'), "
                'unresolved=(SELECT COUNT(*) FROM layout_migration_items '
                "WHERE role=? AND direction=? AND status='unresolved'), "
                'peak_extra_bytes=?,completed_at=?,updated_at=? WHERE role=?',
                (role, direction, role, direction, peak_extra, _now(), _now(), role))

    total_unresolved = sum(
        _count_unresolved(catalog, direction, role) for role in ROLES)
    with catalog.session(write=True) as db:
        if total_unresolved == 0:
            # 所有条目都已在目标布局取得可信副本：战役完成。
            db.execute("UPDATE layout_campaign SET status='completed',updated_at=?,completed_at=? WHERE id=1",
                       (_now(), _now()))
        else:
            # 仍有盘位两位置都无可信字节（已保留现场）：战役保持 running，
            # 运维跨盘修复/补镜像后 resume 会幂等重试这些条目。
            db.execute("UPDATE layout_campaign SET status='running',updated_at=? WHERE id=1", (_now(),))
    return _status_from_catalog(catalog, volumes)


def _count_unresolved(catalog, direction, role):
    with catalog.session() as db:
        row = db.execute(
            'SELECT COUNT(*) AS n FROM layout_migration_items '
            "WHERE role=? AND direction=? AND status='unresolved'", (role, direction)).fetchone()
    return int(row['n'])


def run_campaign(catalog, volumes, direction, *, crash_after=None, step_delay=0.0, progress=None):
    if direction not in ('up', 'down'):
        raise VaultError('迁移方向只能是 up（前两位→前四位）或 down（前四位→前两位）')
    with run_lock(catalog):
        _begin_campaign(catalog, direction)
        return _run_loop(catalog, volumes, direction, crash_after=crash_after,
                         step_delay=step_delay, progress=progress)


def resume_campaign(catalog, volumes, *, crash_after=None, step_delay=0.0, progress=None):
    with run_lock(catalog):
        campaign = _campaign_row(catalog)
        if campaign is None:
            raise Conflict('没有中断的迁移战役：请先启动 start --direction up 或 rollback')
        if campaign['status'] == 'completed':
            report = _status_from_catalog(catalog, volumes)
            report['resume_note'] = '当前战役已完成，无需继续'
            return report
        direction = campaign['direction']
        return _run_loop(catalog, volumes, direction, crash_after=crash_after,
                         step_delay=step_delay, progress=progress)


# ---------------------------------------------------------------- 状态

def status(db, volumes):
    campaign = db.execute('SELECT * FROM layout_campaign WHERE id=1').fetchone()
    largest = largest_block_size(db, volumes)
    layout_all = volumes.layout_usage()
    roles = {}
    for role in volumes.roots:
        row = db.execute('SELECT * FROM layout_migration WHERE role=?', (role,)).fetchone()
        layout_usage = layout_all[role]
        roles[role] = {
            'direction': row['direction'] if row else None,
            'phase': row['phase'] if row else 'idle',
            'total': row['total'] if row else len({f.digest for f in volumes.scan(role)}),
            'processed': row['processed'] if row else 0,
            'unresolved': row['unresolved'] if row else 0,
            'peak_extra_bytes': row['peak_extra_bytes'] if row else 0,
            'last_digest': row['last_digest'] if row else None,
            'last_action': row['last_action'] if row else None,
            'physical_bytes': volumes.physical_bytes(role),
            'layout': layout_usage,
        }
    items = [dict(row) for row in db.execute(
        'SELECT role,digest,direction,status,action,detail,size,updated_at '
        'FROM layout_migration_items ORDER BY updated_at DESC, role, digest LIMIT 200')]
    return {
        'campaign': dict(campaign) if campaign else None,
        'resumable': bool(campaign and campaign['status'] == 'running'),
        'roles': roles,
        'items': items,
        'space': {
            'largest_block_bytes': largest,
            'slack_blocks': 2,
            'slack_bytes': 2 * largest,
            'note': '每盘迁移峰值新增物理字节不得超过 2 个最大块',
        },
    }


def _status_from_catalog(catalog, volumes):
    with catalog.session() as db:
        return status(db, volumes)


# ---------------------------------------------------------------- CLI

def _cli_printer():
    def report(result, seq, total):
        print(f"  [{result.role} {seq}] {result.digest[:12]} {result.direction} "
              f"{result.status}/{result.action} — {result.detail}", flush=True)
    return report


def print_summary(report):
    campaign = report.get('campaign') or {}
    print(f"迁移战役 {campaign.get('direction')} 状态={campaign.get('status')}")
    for role, info in report['roles'].items():
        layout = info['layout']
        print(f"  盘 {role:7s} 阶段={info['phase']:8s} 进度={info['processed']}/{info['total']} "
              f"未决={info['unresolved']} 峰值新增={info['peak_extra_bytes']} B | "
              f"前两位 {layout['legacy']['files']} 文件/{layout['legacy']['bytes']} B，"
              f"前四位 {layout['new']['files']} 文件/{layout['new']['bytes']} B")
    space = report['space']
    print(f"  空间口径：最大块 {space['largest_block_bytes']} B，"
          f"上限余量 {space['slack_blocks']} 块 = {space['slack_bytes']} B/盘")
    if report.get('resume_note'):
        print(report['resume_note'])


def cli(argv=None):
    parser = argparse.ArgumentParser(
        prog='python3 -m lithvault migrate',
        description='砾仓块目录布局迁移：摘要前两位 <-> 前四位（可中断、可续跑、可切回）')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--data', default=os.environ.get('LITHVAULT_DATA', '.lithvault'))
    common.add_argument('--primary', default=os.environ.get('LITHVAULT_PRIMARY'))
    common.add_argument('--mirror', default=os.environ.get('LITHVAULT_MIRROR'))
    sub = parser.add_subparsers(dest='command', required=True)

    p_status = sub.add_parser('status', parents=[common], help='查看迁移状态与盘面布局')
    p_start = sub.add_parser('start', parents=[common], help='开始一轮新战役（up=升级前四位，down=切回前两位）')
    p_start.add_argument('--direction', choices=('up', 'down'), default='up')
    p_start.add_argument('--crash-after', type=int, default=None,
                         help='演练用：处理完第 N 个条目并落日志后立即终止（模拟掉电）')
    p_start.add_argument('--step-delay', type=float, default=0.0, help='每个条目后的停顿秒数（演练用）')
    p_resume = sub.add_parser('resume', parents=[common], help='继续最近一次未完成的战役')
    p_resume.add_argument('--crash-after', type=int, default=None, help='演练用：再次在第 N 条后掉电')
    p_resume.add_argument('--step-delay', type=float, default=0.0, help='每个条目后的停顿秒数（演练用）')

    args = parser.parse_args(argv)

    from .config import Layout
    from .store import Store
    layout = Layout.at(args.data, args.primary, args.mirror)
    store = Store(layout)
    try:
        if args.command == 'status':
            print(json.dumps(_status_from_catalog(store.catalog, store.volumes),
                             ensure_ascii=False, indent=2))
            return 0
        progress = _cli_printer()
        if args.command == 'start':
            report = run_campaign(store.catalog, store.volumes, args.direction,
                                  crash_after=args.crash_after, step_delay=args.step_delay,
                                  progress=progress)
        else:
            report = resume_campaign(store.catalog, store.volumes,
                                     crash_after=args.crash_after, step_delay=args.step_delay,
                                     progress=progress)
        print_summary(report)
        unresolved = sum(info['unresolved'] for info in report['roles'].values())
        if unresolved:
            print(f'警告：{unresolved} 个条目在所在盘无可信字节，已保留现场；'
                  '请用 /api/heal 或补镜像修复后再次 resume。', file=sys.stderr)
            return 2
        return 0
    except VaultError as exc:
        print(f'迁移失败：{exc}', file=sys.stderr)
        return 1 if exc.status >= 500 else int(exc.status)
