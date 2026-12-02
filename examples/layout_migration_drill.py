"""布局迁移演练：同一批历史对象上验证“掉电后续跑 / 原地切回”与空间上限。

复用 examples/field_walk.py 的同一批历史对象（测绘/北岭、铸造/蓝晶、
测绘/旧轨；共享块、独有块、跨版本历史、两个检查点与镜像补齐），在独立
临时仓中走完整条迁移链路：

  1. 真实 HTTP 服务导入同一批历史对象并冻结两个检查点、补齐镜像；
  2. 构造任务要求的盘面：同一摘要新旧位置各一份且一好一坏（两个方向各一例）、
     一份新旧都好的重复副本、一块盘已先行到前四位、镜像盘两块损坏；
  3. 子进程 CLI 执行 前两位→前四位 升级，处理完第 3 个条目后 os._exit(137)
     模拟中途掉电；掉电期间后台流量持续核对读取字节、巡检、用量与回收预览；
  4. 新进程先 resume 一次：镜像 T 两位置皆坏时条目记 unresolved、CLI 退出码 2
     且损坏现场保留；随后经 HTTP /api/heal 在迁移期间修复镜像 T（运维照常），
     再次 resume 幂等完成升级；逐项核对调和结果与全部历史版本字节；
  5. 子进程 CLI 执行 前四位→前两位 切回，第 2 个条目后再次掉电，新进程
     resume 完成切回；
  6. 退役旧检查点并确认回收，核对回收版本/块、双布局物理删除与实际目录占用；
  7. 5ms 采样器记录每个阶段每盘峰值占用，断言任何阶段峰值相对演练基线的
     新增不超过 2 个最大块（每张盘空闲只够临时多放两个最大块）。

用法：
    python3 examples/layout_migration_drill.py              # 临时仓，成功后清理
    python3 examples/layout_migration_drill.py --keep       # 保留演练仓
    python3 examples/layout_migration_drill.py --workspace DIR
"""
from contextlib import contextmanager
from io import BytesIO
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlencode
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import field_walk as fw  # noqa: E402  同一批历史对象与 HTTP 客户端
from lithvault.config import Layout  # noqa: E402
from lithvault.identity import digest  # noqa: E402
from lithvault.migration import SpaceGuard  # noqa: E402
from lithvault.server import Handler, Server  # noqa: E402
from lithvault.store import Store  # noqa: E402
from lithvault.volumes import Volumes  # noqa: E402

A, B, C = fw.A, fw.B, fw.C
SHARED, OLD, NEW, TAIL = fw.SHARED, fw.OLD, fw.NEW, fw.TAIL

S, O, N, T = (digest(data) for data in (SHARED, OLD, NEW, TAIL))
LARGEST = max(len(data) for data in (SHARED, OLD, NEW, TAIL))
SLACK = 2 * LARGEST

#: 故障注入用的坏字节（与任何真实摘要都不相符）。
BAD_AT_NEW_PRIMARY_S = b'bad-new-decoy@primary/SHARED' * 60
BAD_AT_OLD_MIRROR_O = b'corrupt-old@mirror/OLD' * 60
BAD_AT_OLD_MIRROR_T = b'corrupt-old@mirror/TAIL' * 60


class Report:
    def __init__(self):
        self.failures = []
        self.passes = 0

    def check(self, label, condition, detail=''):
        if condition:
            self.passes += 1
            print(f'  ✓ {label}')
        else:
            self.failures.append((label, detail))
            print(f'  ✗ {label} {detail}')

    def section(self, title):
        print(f'\n=== {title} ===', flush=True)


# ---------------------------------------------------------------- 占用采样

def directory_usage(root):
    """返回 (全部常规文件字节, 常规文件数, 64 位摘要块文件字节, 块文件数)。"""
    all_bytes = all_files = block_bytes = block_files = 0
    for dirpath, _dirs, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                size = os.lstat(full).st_size
            except OSError:
                continue
            all_bytes += size
            all_files += 1
            if len(name) == 64 and all(c in '0123456789abcdef' for c in name):
                block_bytes += size
                block_files += 1
    return all_bytes, all_files, block_bytes, block_files


class Meter(threading.Thread):
    def __init__(self, roots):
        super().__init__(daemon=True)
        self.roots = roots
        self._stop_event = threading.Event()
        self.phase = 'init'
        self.peaks = {}
        self.lock = threading.Lock()

    def set_phase(self, phase):
        self.phase = phase

    def stop(self):
        self._stop_event.set()
        self.join(timeout=5)

    def run(self):
        while not self._stop_event.is_set():
            for role, root in self.roots.items():
                used, _files, _b, _bf = directory_usage(root)
                with self.lock:
                    key = (self.phase, role)
                    self.peaks[key] = max(self.peaks.get(key, 0), used)
            self._stop_event.wait(0.005)

    def peak(self, phase, role):
        with self.lock:
            return self.peaks.get((phase, role), 0)


# ---------------------------------------------------------------- 后台流量

class Traffic(threading.Thread):
    """迁移窗口内持续读取历史版本、巡检、查用量、预览回收。"""

    def __init__(self, call, expected, checkpoint_ids, a_version):
        super().__init__(daemon=True)
        self.call = call
        self.expected = expected
        self.before, self.after = checkpoint_ids
        self.a_version = a_version
        self._stop_event = threading.Event()
        self.errors = []

    def stop(self):
        self._stop_event.set()
        self.join(timeout=10)

    def run(self):
        while not self._stop_event.is_set():
            try:
                self.once()
            except Exception as exc:  # 流量线程只记录，主线程汇总判定
                self.errors.append(f'{type(exc).__name__}: {exc}')
            self._stop_event.wait(0.02)

    def once(self):
        for (key, version), payload in self.expected.items():
            data = self.call('/objects/content?' + urlencode({'key': key, 'version': version}))
            if data != payload:
                raise AssertionError(f'读取字节不符 {key} v{version}: {len(data)} != {len(payload)}')
        # 半开区间与空区间（与 field_walk/read 同口径）。
        slice_data = self.call('/objects/content?' + urlencode(
            {'key': A, 'version': self.a_version, 'start': len(SHARED) - 2, 'end': len(SHARED) + 3}))
        if slice_data != SHARED[-2:] + OLD[:3]:
            raise AssertionError('区间读取字节不符')
        empty = self.call('/objects/content?' + urlencode({'key': A, 'version': self.a_version,
                                                           'start': 10, 'end': 10}))
        if empty != b'':
            raise AssertionError('空区间必须返回空字节')
        for checkpoint in (self.before, self.after):
            scrub = self.call(f'/checkpoints/{checkpoint}/scrub')
            if not all(obj['readable'] for obj in scrub['objects']):
                raise AssertionError(f'检查点 {checkpoint} 出现不可读对象: {scrub["objects"]}')
        usage = self.call('/usage')
        if set(usage['physical_bytes']) != {'primary', 'mirror'}:
            raise AssertionError('用量口径缺少盘位')
        plan = self.call('/reclaim', {}, verb='POST', expected=201)
        if plan['blocks'] or plan['versions']:
            raise AssertionError(f'检查点均在时不应有回收候选: {plan["versions"]} / {plan["blocks"]}')


# ---------------------------------------------------------------- HTTP 服务

@contextmanager
def http_vault(ws):
    class QuietHandler(Handler):
        def log_message(self, *_args):
            pass

    class DrillServer(Server):
        def __init__(self, address, store):
            self.store = store
            from http.server import ThreadingHTTPServer
            ThreadingHTTPServer.__init__(self, address, QuietHandler)

    store = Store(Layout.at(ws))
    server = DrillServer(('127.0.0.1', 0), store)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        yield fw.client(base), store, base
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


# ---------------------------------------------------------------- 子进程 CLI

def launch_cli(ws, args, log_path):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, 'wb')  # noqa: SIM115  进程结束后由调用方关闭
    # args 形如 ['migrate', 'start', '--direction', 'up', ...]
    cmd = [sys.executable, '-m', 'lithvault', *args, '--data', str(ws)]
    env = dict(os.environ)
    env['PYTHONPATH'] = str(ROOT) + os.pathsep + env.get('PYTHONPATH', '')
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=log,
                             stderr=subprocess.STDOUT)
    return proc, log


def run_migration_window(ws, phase, args, expect_rc, meter, call, expected, cp_ids, a_version, report, log_name):
    meter.set_phase(phase)
    traffic = Traffic(call, expected, cp_ids, a_version)
    traffic.start()
    log_path = ws / 'logs' / f'{log_name}.log'
    proc, log_handle = launch_cli(ws, args, log_path)
    try:
        rc = proc.wait(timeout=180)
    finally:
        traffic.stop()
        log_handle.close()
        meter.set_phase('idle')
    text = log_path.read_text(encoding='utf-8', errors='replace')
    report.check(f'[{phase}] CLI 退出码 {expect_rc}（实际 {rc}）', rc == expect_rc,
                  f'日志尾部:\n{text[-1200:]}')
    report.check(f'[{phase}] 迁移窗口内后台流量无错误', not traffic.errors,
                '; '.join(traffic.errors[:3]))
    return rc, text


# ---------------------------------------------------------------- 盘面核对

def probe_at(vol, role, digest, layout):
    path = vol.path_for(role, digest, 4 if layout == 'new' else 2)
    return vol.probe_path(path, digest), path


def topology_check(report, vol, expected, label):
    """expected: {(role, digest): (layout, payload)}；同时要求另一布局路径不存在。"""
    for (role, digest), (layout, payload) in sorted(expected.items()):
        probe, path = probe_at(vol, role, digest, layout)
        other = 'old' if layout == 'new' else 'new'
        other_probe, other_path = probe_at(vol, role, digest, other)
        ok = probe.state == 'valid' and probe.data == payload
        report.check(f'{label} {role}/{digest[:8]} 位于{ "前四位" if layout == "new" else "前两位"}且字节正确',
                     ok, f'state={probe.state} size={probe.size} path={path}')
        report.check(f'{label} {role}/{digest[:8]} 的{"前两位" if other == "old" else "前四位"}旧/冗余路径已移除',
                     other_probe.state == 'missing', f'other={other_probe.state} path={other_path}')


def layout_counts(vol):
    counts = {}
    for role in vol.roots:
        usage = vol.layout_usage()[role]
        counts[role] = (usage['legacy']['files'], usage['new']['files'],
                        usage['legacy']['bytes'], usage['new']['bytes'])
    return counts


# ---------------------------------------------------------------- 主演练

def main():
    parser = argparse.ArgumentParser(description='砾仓布局迁移掉电/切回演练')
    parser.add_argument('--workspace', help='保留并使用指定演练仓目录')
    parser.add_argument('--keep', action='store_true', help='演练结束后保留临时仓')
    args = parser.parse_args()

    owns_workspace = args.workspace is None
    if args.workspace:
        ws = Path(args.workspace).expanduser().resolve()
        ws.mkdir(parents=True, exist_ok=True)
    else:
        ws = Path(tempfile.mkdtemp(prefix='lithvault-migrate-drill-'))
    print(f'演练仓: {ws}')
    print(f'同一批历史对象块: SHARED={S[:12]}({len(SHARED)}B) OLD={O[:12]}({len(OLD)}B) '
          f'NEW={N[:12]}({len(NEW)}B) TAIL={T[:12]}({len(TAIL)}B)')
    print(f'空间模型: 最大块 L={LARGEST} B，每盘临时余量上限 2L={SLACK} B')

    report = Report()
    meter = Meter({'primary': ws / 'primary', 'mirror': ws / 'mirror'})
    meter.start()

    try:
        with http_vault(ws) as (call, server_store, base):
            # -------------------------------------------------- 1. 同一批历史对象
            report.section('1. 导入同一批历史对象（HTTP 生产路径）')
            a, b, c, before, later, b2, after = fw.seed(call)
            expected = {
                (A, a): SHARED + OLD + SHARED,
                (A, later): SHARED + NEW,
                (B, b): SHARED + TAIL,
                (B, b2): SHARED + TAIL,
                (C, c): OLD,
            }
            cp_ids = (before, after)
            for (key, version), payload in expected.items():
                data = call('/objects/content?' + urlencode({'key': key, 'version': version}))
                report.check(f'历史读取 {key} v{version} 字节正确', data == payload,
                              f'got {len(data)} B')
            counts0 = layout_counts(Volumes(Layout.at(ws)))
            report.check('初始盘面全部为前两位布局',
                         all(c[0] > 0 and c[1] == 0 for c in counts0.values()), str(counts0))

            vol = Volumes(Layout.at(ws))
            baseline = {role: vol.disk_used(role) for role in vol.roots}
            print(f'迁移前每盘实际占用基线: primary={baseline["primary"]} B, '
                  f'mirror={baseline["mirror"]} B（含场景注入前的历史数据）')

            # 服务进程内的空间守卫：模拟“每盘空闲只够两个最大块”的硬上限。
            guard = SpaceGuard(server_store.volumes, LARGEST, slack_blocks=2, baseline=baseline)
            server_store.volumes.guard = guard

            # -------------------------------------------------- 2. 故障拓扑
            report.section('2. 构造一好一坏 / 新旧并存 / 两盘进度不同的盘面')
            def write(path, payload):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)

            def move(src, dst):
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)

            # 主盘 SHARED：旧位置好字节（种子写入），新位置是损坏诱饵（好旧坏新）。
            write(vol.new_path('primary', S), BAD_AT_NEW_PRIMARY_S)
            # 主盘 NEW：已经先行迁到前四位（旧位置移走）——主盘进度领先。
            move(vol.old_path('primary', N), vol.new_path('primary', N))
            # 主盘 TAIL：新旧各一份且都正确（早先尝试留下的重复副本）。
            write(vol.new_path('primary', T), TAIL)
            # 镜像盘 OLD：旧位置被损坏，新位置有正确字节（坏旧好新）。
            write(vol.old_path('mirror', O), BAD_AT_OLD_MIRROR_O)
            write(vol.new_path('mirror', O), OLD)
            # 镜像盘 TAIL：旧位置损坏、新位置缺失（该盘暂无可信副本，待修复）。
            write(vol.old_path('mirror', T), BAD_AT_OLD_MIRROR_T)

            topology_now = {}
            for role, dgst in [('primary', S), ('primary', O), ('primary', N), ('primary', T),
                               ('mirror', S), ('mirror', O), ('mirror', T)]:
                op, _ = probe_at(vol, role, dgst, 'old')
                np_, _ = probe_at(vol, role, dgst, 'new')
                topology_now[(role, dgst)] = (op.state, np_.state)
            report.check('主盘 S 呈现 旧valid/新corrupt',
                          topology_now[('primary', S)] == ('valid', 'corrupt'), str(topology_now[('primary', S)]))
            report.check('镜像 O 呈现 旧corrupt/新valid',
                          topology_now[('mirror', O)] == ('corrupt', 'valid'), str(topology_now[('mirror', O)]))
            report.check('主盘 T 呈现 新旧均valid（重复副本）',
                          topology_now[('primary', T)] == ('valid', 'valid'), str(topology_now[('primary', T)]))
            report.check('主盘 N 呈现 仅新位置valid（进度领先）',
                          topology_now[('primary', N)] == ('missing', 'valid'), str(topology_now[('primary', N)]))
            report.check('镜像 T 呈现 旧corrupt/新missing（待修复）',
                          topology_now[('mirror', T)] == ('corrupt', 'missing'), str(topology_now[('mirror', T)]))

            # -------------------------------------------------- 3. 升级中途掉电
            report.section('3. 前两位→前四位升级，第 3 条后掉电（子进程真实终止）')
            rc, log_text = run_migration_window(
                ws, 'up-crash',
                ['migrate', 'start', '--direction', 'up', '--crash-after', '3', '--step-delay', '0.2'],
                137, meter, call, expected, cp_ids, a, report, 'up-crash')
            report.check('掉电模拟日志包含第 3 个条目', '[primary 3]' in log_text, log_text[-400:])

            with server_store.catalog.session() as db:
                item_count = db.execute(
                    "SELECT COUNT(*) AS n FROM layout_migration_items WHERE direction='up'").fetchone()['n']
                primary_done = db.execute(
                    "SELECT COUNT(*) AS n FROM layout_migration_items WHERE direction='up' AND role='primary'").fetchone()['n']
                mirror_done = db.execute(
                    "SELECT COUNT(*) AS n FROM layout_migration_items WHERE direction='up' AND role='mirror'").fetchone()['n']
                campaign = db.execute('SELECT status,direction FROM layout_campaign WHERE id=1').fetchone()
            report.check('逐条日志已持久化 3 条（掉电不丢进度）', item_count == 3, f'count={item_count}')
            report.check('掉电时主盘处理 3 条、镜像盘 0 条（两盘进度不同）',
                          primary_done == 3 and mirror_done == 0, f'primary={primary_done} mirror={mirror_done}')
            report.check('战役停留在 running（可继续/可撤回）',
                          campaign is not None and dict(campaign) == {'status': 'running', 'direction': 'up'},
                          str(dict(campaign) if campaign else None))

            # 掉电后的盘面定格：第 4 个主盘条目 S（好旧坏新）尚未处理。
            ps_old, _ = probe_at(vol, 'primary', S, 'old')
            ps_new, _ = probe_at(vol, 'primary', S, 'new')
            report.check('掉电定格：主盘 S 仍是 旧可信+新损坏，等待续跑调和',
                          ps_old.state == 'valid' and ps_new.state == 'corrupt',
                          f'old={ps_old.state} new={ps_new.state}')
            # 掉电后读取仍然全部精确（双布局探测 + 跨盘回退）。
            for (key, version), payload in expected.items():
                data = call('/objects/content?' + urlencode({'key': key, 'version': version}))
                report.check(f'掉电后读取 {key} v{version} 仍精确', data == payload)

            # -------------------------------------------------- 4. 续跑：未决保留现场 → 修复 → 再续
            report.section('4. resume 续跑：镜像 T 两位置皆坏记未决并保留现场，'
                           '迁移期间 /api/heal 修复后再次 resume 完成升级')
            # 4a. 不先修复直接 resume：其余条目全部调和；镜像 T 两个位置都无可信
            #     字节，走 unresolved 分支（不删任何文件），CLI 以退出码 2 收尾。
            run_migration_window(
                ws, 'up-resume-partial', ['migrate', 'resume', '--step-delay', '0.08'],
                2, meter, call, expected, cp_ids, a, report, 'up-resume-partial')
            migration = call('/migration')
            report.check('存在未决条目时战役保持 running（修复后可继续）',
                         migration['campaign']['status'] == 'running', str(migration['campaign']))
            report.check('仅镜像 T 为未决（主盘全部 done）',
                         migration['roles']['mirror']['unresolved'] == 1
                         and migration['roles']['primary']['unresolved'] == 0,
                         json.dumps(migration['roles'], ensure_ascii=False))
            mt_old, _ = probe_at(vol, 'mirror', T, 'old')
            mt_new, _ = probe_at(vol, 'mirror', T, 'new')
            report.check('未决时损坏现场原样保留（旧坏文件未清理、新位置不存在）',
                         mt_old.state == 'corrupt' and mt_new.state == 'missing',
                         f'old={mt_old.state} new={mt_new.state}')
            data = call('/objects/content?' + urlencode({'key': B, 'version': b}))
            report.check('镜像 T 未决期间 B 版本仍经主盘回退读出正确字节', data == SHARED + TAIL)

            # 4b. 迁移业务照常：经 HTTP heal 从主盘可信副本修复镜像 T（写入目标新布局）。
            meter.set_phase('up-heal')
            heal = fw.post(call, '/heal', {'digest': T, 'target': 'mirror'})
            meter.set_phase('idle')
            report.check('镜像 T 修复成功（从主盘可信字节写入前四位新布局）',
                         heal.get('state') == 'healed', str(heal))
            mt_new, mt_path = probe_at(vol, 'mirror', T, 'new')
            report.check('修复后镜像 T 前四位位置字节正确', mt_new.state == 'valid' and mt_new.data == TAIL,
                         f'state={mt_new.state} path={mt_path}')

            # 4c. 再次 resume：幂等重扫，调和 T（删除坏旧副本），战役完成。
            run_migration_window(
                ws, 'up-resume-fixed', ['migrate', 'resume', '--step-delay', '0.08'],
                0, meter, call, expected, cp_ids, a, report, 'up-resume-fixed')

            migration = call('/migration')
            report.check('升级战役状态 completed', migration['campaign']['status'] == 'completed',
                         str(migration['campaign']))
            report.check('两盘均 done 且无未决条目',
                         all(r['phase'] == 'done' and r['unresolved'] == 0 for r in migration['roles'].values()),
                         json.dumps(migration['roles'], ensure_ascii=False))
            topology_check(report, vol, {
                ('primary', S): ('new', SHARED), ('primary', O): ('new', OLD),
                ('primary', N): ('new', NEW), ('primary', T): ('new', TAIL),
                ('mirror', S): ('new', SHARED), ('mirror', O): ('new', OLD),
                ('mirror', T): ('new', TAIL),
            }, '升级完成')
            counts_up = layout_counts(vol)
            report.check('升级后盘上不存在前两位块文件',
                         all(c[0] == 0 for c in counts_up.values()), str(counts_up))

            # 读取字节 / 巡检 / 用量 / 恢复包逐项核对。
            for (key, version), payload in expected.items():
                data = call('/objects/content?' + urlencode({'key': key, 'version': version}))
                report.check(f'升级后读取 {key} v{version} 字节一致', data == payload)
            for checkpoint in cp_ids:
                scrub = call(f'/checkpoints/{checkpoint}/scrub')
                report.check(f'升级后巡检检查点 {checkpoint} 全部对象可读',
                             all(o['readable'] for o in scrub['objects']), str(scrub['objects']))
            usage = call('/usage')
            for role in ('primary', 'mirror'):
                report.check(f'/usage 物理字节按实际文件计数（{role}）',
                             usage['physical_bytes'][role] == vol.physical_bytes(role),
                             f"api={usage['physical_bytes'][role]} disk={vol.physical_bytes(role)}")
                report.check(f'/usage 布局拆分与扫描一致（{role}）',
                             usage['layout_bytes'][role]['new'] == vol.layout_usage()[role]['new']['bytes']
                             and usage['layout_bytes'][role]['legacy'] == 0,
                             str(usage['layout_bytes'][role]))
            with ZipFile(BytesIO(call(f'/checkpoints/{after}/bundle'))) as archive:
                manifest = json.loads(archive.read('manifest.json'))
                bundle_ok = manifest['format'] == 1 and len(manifest['objects']) == 2
                for item in manifest['objects']:
                    blob = archive.read(item['path'])
                    bundle_ok &= digest(blob) == item['sha256'] and blob == expected[(item['key'], item['version'])]
                report.check('升级后恢复 ZIP（after 检查点）清单与字节全部可核验', bundle_ok)

            # 服务进程空间守卫从未越界。
            for role in ('primary', 'mirror'):
                report.check(f'服务侧 SpaceGuard {role} 峰值未越上限',
                             guard.peak[role] <= guard.ceiling[role],
                             f"peak={guard.peak[role]} ceiling={guard.ceiling[role]}")

            # -------------------------------------------------- 5. 原地切回 + 再次掉电续跑
            report.section('5. 原地切回前两位布局：第 2 条后掉电，新进程 resume 完成')
            run_migration_window(
                ws, 'down-crash',
                ['migrate', 'start', '--direction', 'down', '--crash-after', '2', '--step-delay', '0.2'],
                137, meter, call, expected, cp_ids, a, report, 'down-crash')
            with server_store.catalog.session() as db:
                down_items = db.execute(
                    "SELECT COUNT(*) AS n FROM layout_migration_items WHERE direction='down'").fetchone()['n']
            report.check('切回掉电前持久化 2 条', down_items == 2, f'count={down_items}')
            # 切回崩溃定格：主盘前两个摘要（OLD、NEW）已回到前两位，TAIL/SHARED 仍在前四位。
            po_old, _ = probe_at(vol, 'primary', O, 'old')
            pn_old, _ = probe_at(vol, 'primary', N, 'old')
            pt_new, _ = probe_at(vol, 'primary', T, 'new')
            ps_new, _ = probe_at(vol, 'primary', S, 'new')
            report.check('切回掉电定格：主盘 OLD/NEW 已回前两位',
                          po_old.state == 'valid' and po_old.data == OLD
                          and pn_old.state == 'valid' and pn_old.data == NEW,
                          f'O={po_old.state}/{po_old.size} N={pn_old.state}/{pn_old.size}')
            report.check('切回掉电定格：主盘 TAIL/SHARED 仍在前四位（两盘/条目进度不同）',
                          pt_new.state == 'valid' and ps_new.state == 'valid',
                          f'T={pt_new.state} S={ps_new.state}')
            for (key, version), payload in expected.items():
                data = call('/objects/content?' + urlencode({'key': key, 'version': version}))
                report.check(f'切回中途掉电后读取 {key} v{version} 仍精确', data == payload)

            run_migration_window(
                ws, 'down-resume', ['migrate', 'resume', '--step-delay', '0.1'],
                0, meter, call, expected, cp_ids, a, report, 'down-resume')

            migration = call('/migration')
            report.check('切回战役状态 completed（direction=down）',
                         migration['campaign']['status'] == 'completed'
                         and migration['campaign']['direction'] == 'down', str(migration['campaign']))
            report.check('切回后两盘 done 且无未决',
                         all(r['phase'] == 'done' and r['unresolved'] == 0 for r in migration['roles'].values()))
            topology_check(report, vol, {
                ('primary', S): ('old', SHARED), ('primary', O): ('old', OLD),
                ('primary', N): ('old', NEW), ('primary', T): ('old', TAIL),
                ('mirror', S): ('old', SHARED), ('mirror', O): ('old', OLD),
                ('mirror', T): ('old', TAIL),
            }, '切回完成')
            counts_down = layout_counts(vol)
            report.check('切回后盘上不存在前四位块文件',
                         all(c[1] == 0 for c in counts_down.values()), str(counts_down))
            leftover_new_dirs = [str(p.relative_to(ws)) for role in vol.roots
                                 for p in vol.roots[role].iterdir()
                                 if p.is_dir() and len(p.name) == 4]
            report.check('前四位空目录已清理', not leftover_new_dirs, str(leftover_new_dirs))
            for (key, version), payload in expected.items():
                data = call('/objects/content?' + urlencode({'key': key, 'version': version}))
                report.check(f'切回后读取 {key} v{version} 字节一致', data == payload)
            with ZipFile(BytesIO(call(f'/checkpoints/{before}/bundle'))) as archive:
                manifest = json.loads(archive.read('manifest.json'))
                bundle_ok = manifest['format'] == 1 and len(manifest['objects']) == 3
                for item in manifest['objects']:
                    blob = archive.read(item['path'])
                    bundle_ok &= digest(blob) == item['sha256'] and blob == expected[(item['key'], item['version'])]
                report.check('切回后恢复 ZIP（before 检查点，含 C/旧轨）完整可核验', bundle_ok)

            # -------------------------------------------------- 6. 回收结果
            report.section('6. 退役旧检查点并执行回收，核对结果与实际占用')
            occ_before = {role: vol.physical_bytes(role) for role in vol.roots}
            retire = fw.post(call, f'/checkpoints/{before}/retire')
            report.check('旧检查点退役成功', retire.get('status') == 'retired', str(retire))
            plan = fw.post(call, '/reclaim', expected=201)
            plan_digests = [b['digest'] for b in plan['blocks']]
            report.check('回收候选块恰为无根的 OLD（其余四块仍受 after/头引用）',
                          plan_digests == [O], str(plan_digests))
            report.check('回收候选版本恰为 a/b/c（北岭 v1、蓝晶 v1、旧轨 v1）',
                          sorted(plan['versions']) == sorted([a, b, c]), str(plan['versions']))
            report.check('回收预估字节按双盘实际文件计为 2×OLD',
                          plan['bytes'] == 2 * len(OLD), f"plan_bytes={plan['bytes']}")
            report.check('回收位置明细覆盖主盘与镜像盘',
                          plan['blocks'][0]['locations'].get('primary') == len(OLD)
                          and plan['blocks'][0]['locations'].get('mirror') == len(OLD),
                          str(plan['blocks'][0]['locations']))
            applied = fw.post(call, f"/reclaim/{plan['id']}/apply")
            report.check('回收执行删除 3 个版本、1 个块',
                          applied.get('deleted_versions') == 3 and applied.get('deleted_blocks') == 1,
                          str(applied))
            for role in ('primary', 'mirror'):
                for layout_len in (2, 4):
                    p = vol.path_for(role, O, layout_len)
                    report.check(f'OLD 在 {role} 的前{layout_len}路径均已删除', not p.exists(), str(p))
            occ_after = {role: vol.physical_bytes(role) for role in vol.roots}
            report.check('主盘实际占用恰好释放 1500 B',
                          occ_before['primary'] - occ_after['primary'] == len(OLD),
                          f"{occ_before['primary']} -> {occ_after['primary']}")
            report.check('镜像盘实际占用恰好释放 1500 B',
                          occ_before['mirror'] - occ_after['mirror'] == len(OLD),
                          f"{occ_before['mirror']} -> {occ_after['mirror']}")
            usage_after = call('/usage')
            report.check('回收后 /usage 与实际目录占用一致',
                          all(usage_after['physical_bytes'][r] == occ_after[r] for r in vol.roots),
                          str(usage_after['physical_bytes']))
            report.check('回收后当前对象读取仍是新版字节',
                          call('/objects/content?' + urlencode({'key': A})) == SHARED + NEW
                          and call('/objects/content?' + urlencode({'key': B})) == SHARED + TAIL)
            call('/objects/content?' + urlencode({'key': C}), expected=404)
            call('/objects/content?' + urlencode({'key': A, 'version': a}), expected=404)
            call('/objects/content?' + urlencode({'key': C, 'version': c}), expected=404)
            report.check('被回收的历史版本/删除标记键返回 404', True)
            scrub_after = call(f'/checkpoints/{after}/scrub')
            report.check('回收后 after 检查点巡检仍全部可读',
                          all(o['readable'] for o in scrub_after['objects']))

            # -------------------------------------------------- 7. 空间峰值
            report.section('7. 迁移峰值与空间上限核对（5ms 采样）')
            phases = ['up-crash', 'up-resume-partial', 'up-heal', 'up-resume-fixed',
                      'down-crash', 'down-resume']
            peak_rows = []
            space_ok = True
            for phase in phases:
                for role in ('primary', 'mirror'):
                    peak = meter.peak(phase, role)
                    extra = peak - baseline[role]
                    within = peak <= baseline[role] + SLACK
                    space_ok &= within
                    peak_rows.append((phase, role, baseline[role], peak, extra, SLACK, within))
                    report.check(f'[{phase}] {role} 峰值 {peak} B ≤ 基线 {baseline[role]} + 2L({SLACK})',
                                 within, f'extra={extra}')
            # 守卫自身的拒绝能力自检：用零占用的假盘验证阈值逻辑——
            # 超过 2L 的写入必须被拒（507），单个最大块写入放行。
            class FakeVolumes:
                roots = {'primary': None, 'mirror': None}

                def disk_used(self, role):
                    return 0

            tight = SpaceGuard(FakeVolumes(), LARGEST, slack_blocks=2,
                               baseline={'primary': 0, 'mirror': 0})
            rejected = False
            try:
                tight.before_write('primary', SLACK + 1)
            except Exception as exc:
                rejected = getattr(exc, 'status', None) == 507
            tight.before_write('primary', LARGEST)
            report.check('SpaceGuard 对超过两个最大块的写入拒绝（507），块内写入放行', rejected)

            print('\n  阶段峰值表（全部常规文件字节，含临时文件）：')
            print(f"  {'阶段':12s} {'盘位':8s} {'基线 B':>9s} {'峰值 B':>9s} {'峰值-基线':>10s} {'上限 2L':>9s}")
            for phase, role, base, peak, extra, slack, ok in peak_rows:
                print(f'  {phase:12s} {role:8s} {base:9d} {peak:9d} {extra:+10d} {slack:9d}  {"OK" if ok else "BREACH"}')
            print(f'  L={LARGEST} B, 2L={SLACK} B；迁移为同盘原子改名，'
                  f'唯一的额外完整块写入是迁移期间对镜像 T 的修复（{len(TAIL)} B + 临时文件）。')

    finally:
        meter.stop()
        if owns_workspace and not args.keep and not report.failures:
            shutil.rmtree(ws, ignore_errors=True)
            print(f'\n演练仓已清理: {ws}')
        else:
            print(f'\n演练仓保留于: {ws}')

    print(f'\n结果：{report.passes} 项检查通过，{len(report.failures)} 项失败。')
    if report.failures:
        for label, detail in report.failures:
            print(f'  FAIL {label} :: {detail[:300]}')
        return 1
    print('布局迁移演练全部通过：掉电续跑、原地切回、一好一坏调和、双盘进度差异、'
          '读取字节、回收结果、目录占用与迁移峰值均符合预期。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
